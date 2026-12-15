"""Pin an agent definition to exact content so a run can be reproduced and audited.

Every file is read once; the same bytes are digested and used, so what ran is what was pinned.
"""

import contextlib
import hashlib
import io
import subprocess
import tarfile
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .components import (
    SEARCH_DIRS,
    ComponentError,
    ComponentSet,
    PinMismatch,
    ResolvedComponent,
    apply_components,
    parse_ref,
    resolve_components,
)
from .gitrepo import GitError, GitRepo, run_git, safe_relpath
from .model_settings import settings_problems
from .models import (
    AgentDefinition,
    McpServerManifest,
    ModelEndpointProfile,
    SandboxProfile,
    Variant,
)
from .registry import (
    _ID_CHARS,
    AgentRegistry,
    McpServerRegistry,
    ModelProfileRegistry,
    SandboxProfileRegistry,
)
from .tools import BUILTIN_TOOL_NAMES, SANDBOXED_TOOLS, tool_limit_problems
from .variants import (
    VariantError,
    apply_overrides,
    apply_variant,
    overrides_bytes,
    parse_overrides,
    selected_components,
    split_ref,
)


class ResolveError(Exception):
    """The definition cannot be pinned (unknown agent, profile or unreadable file)."""


class PinRefused(ResolveError):
    """The local content no longer matches what maef.lock pins (a component changed since `maef lock`)."""

    code = "lock_stale"


class VariantRefused(ResolveError):
    """`agent@variant` names no variant, or the variant is invalid or widens the base agent."""

    def __init__(self, error: VariantError):
        super().__init__(str(error))
        self.code = error.code
        self.known = error.known


class JudgePin(BaseModel):
    """The judge a suite grades with (grader type `judge`): its model profile and rubric, pinned by digest."""

    model_config = ConfigDict(frozen=True)
    profile_id: str
    profile_digest: str | None  # sha256 hex of the profile file, like `PinnedDefinition.profile_digest`
    rubric_digest: str
    repeats: int = 1


class TaskSuitePin(BaseModel):
    """The task suite from files (`tasks/<id>/`) an experiment run draws its task from, pinned by content digest.
    Recorded in the run manifest; absent for a built-in task family."""

    model_config = ConfigDict(frozen=True)
    id: str
    digest: str  # `sha256:<hex>` tree digest of task.yaml and cases.jsonl
    cases: int
    cases_per_run: int = 1
    judge: JudgePin | None = None
    grader_image: str | None = None  # the custom image of a python or command grader; None for the default


class PinnedDefinition(BaseModel):
    """An agent and its model profile pinned to exact content, ready for admission."""

    # Bytes cross the worker boundary as base64 JSON.
    model_config = ConfigDict(frozen=True, ser_json_bytes="base64", val_json_bytes="base64")
    agent: AgentDefinition
    profile: ModelEndpointProfile
    # The system prompt, decoded from the exact bytes included in definition_digest.
    instructions: str
    # Instructions and skills by agent-relative path, as pinned; tools read these, never the live tree.
    files: dict[str, bytes] = Field(default_factory=dict)
    # The exact agent.yaml bytes (the one digested file not in `files`), so a worker can re-verify the digest.
    definition_bytes: bytes = b""
    # The variant applied to agent.yaml (`agent@variant`); None for the base agent. `agent` is the
    # effective definition, and the name is part of definition_digest.
    variant: str | None = None
    # The inline overlay applied after the variant, as canonical JSON (see variants.overrides_bytes); empty
    # when there is none. Digested (only when present), so a worker re-derives `agent` from agent.yaml, the
    # variant and these bytes.
    overrides_bytes: bytes = b""
    git_rev: str | None
    # True when the agent directory has uncommitted changes; the digest still pins the content.
    dirty: bool
    definition_digest: str
    profile_digest: str
    # The sandbox profile pinned the same way; None when the agent uses no sandboxed tools and none was found.
    sandbox: SandboxProfile | None = None
    sandbox_digest: str | None = None
    # Pinned MCP server manifests, in the agent's order, and their exact bytes by server id
    # (digested, so a worker can re-verify them).
    mcp_servers: list[McpServerManifest] = Field(default_factory=list)
    mcp_bytes: dict[str, bytes] = Field(default_factory=dict)
    # The components agent.yaml lists (`components:`), resolved and pinned (A.1); empty for an agent that lists none.
    # Their files are in `files` under `components/<kind>/<name>/`, and the effective `agent` already includes them.
    components: list[ResolvedComponent] = Field(default_factory=list)
    # True when an agent with components was admitted without a matching maef.lock (dev-mode --no-lock, A.2).
    unlocked: bool = False
    # B.1: the task suite the run's experiment draws from, when it is a suite from files; set at admission.
    task_suite: TaskSuitePin | None = None

    def system_prompt(self) -> str:
        """The system prompt a run sends, per `agent.runtime.skills_mode`.

        on_demand: exactly `instructions`, byte for byte. Skills are listed in the definition and read with
        read_agent_file.

        inline: `instructions`, then each pinned skill file (the paths in `agent.skills`, sorted by path) as

            <skill path="skills/x/SKILL.md">
            ...file text...
            </skill>

        preceded by a blank line, with one blank line between blocks. Only the files the agent lists as skills
        are included (a skill is a pinned file, so what is rendered is exactly what was digested). The file text
        is inserted unmodified; a file containing `</skill>` is not escaped. read_agent_file stays available.

        Plugin prompt fragments are appended after all of that, one heading per plugin in the order the agent
        declares its components, each plugin's fragments in file-name order: a plugin adds text, it never
        replaces the agent's instructions."""
        prompt = self.instructions
        if self.agent.runtime.skills_mode == "inline" and self.agent.skills:
            blocks = [
                f'<skill path="{path}">\n{self.files[path].decode("utf-8")}\n</skill>'
                for path in sorted(self.agent.skills)
            ]
            prompt = self.instructions + "\n\n" + "\n\n".join(blocks)
        for record in self.components:
            if record.kind != "plugin":
                continue
            fragments = [entry.split(":", 1)[1] for entry in record.contributes if entry.startswith("prompt:")]
            fragments = [path for path in fragments if path in self.files]
            if fragments:
                prompt += f"\n\n## From plugin {record.name}"
                prompt += "".join(f"\n\n{self.files[path].decode('utf-8')}" for path in fragments)
        return prompt


def skills_inline_problems(agent: AgentDefinition, files: Mapping[str, bytes]) -> list[str]:
    """Why `skills_mode: inline` cannot render: a pinned skill file that is not UTF-8 text."""
    if agent.runtime.skills_mode != "inline":
        return []
    out = []
    for path in sorted(agent.skills):
        try:
            files[path].decode("utf-8")
        except UnicodeDecodeError:
            out.append(f"skills_mode inline needs UTF-8 text, but skill file {path} is not")
        except KeyError:
            continue
    return out


def _git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10, check=True)  # noqa: S603, S607  argv list, no shell; fixed 'git' executable and non-user-controlled arguments
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip()


def _digest(parts: list[tuple[str, bytes]]) -> str:
    """sha256 over (name, length, bytes) records, so file boundaries cannot be shifted."""
    h = hashlib.sha256()
    for name, data in parts:
        h.update(f"{name}\0{len(data)}\0".encode())
        h.update(data)
    return h.hexdigest()


def compute_definition_digest(
    agent_yaml: bytes,
    files: Mapping[str, bytes],
    mcp_bytes: Mapping[str, bytes] | None = None,
    variant: str | None = None,
    overrides: bytes = b"",
) -> str:
    """The digest recorded at admission: agent.yaml first, then `files` in pinned order, then each
    MCP manifest (as `mcp-servers/<id>.yaml`, sorted by id; none adds nothing, so definitions
    without MCP servers keep their earlier digests), then the variant name as a `variant` record
    (the base agent adds nothing, so its digest is unchanged), then the inline overlay's canonical JSON as an
    `overrides` record (none adds nothing, so runs without overrides keep their digests). Workers recompute
    it over the bytes they were handed."""
    mcp = [(f"mcp-servers/{sid}.yaml", data) for sid, data in sorted((mcp_bytes or {}).items())]
    tail = [("variant", variant.encode())] if variant is not None else []
    if overrides:
        tail.append(("overrides", overrides))
    return _digest([("agent.yaml", agent_yaml), *files.items(), *mcp, *tail])


def derive_agent(
    agent_yaml: bytes, variant: str | None, overlay: bytes = b"", components: Iterable[ResolvedComponent] = ()
) -> AgentDefinition:
    """The effective agent from (agent.yaml bytes, components, variant, canonical overlay JSON): validate, apply
    the components, then the variant, then the overlay. `resolve` pins exactly this (it validates the same file and
    applies the same steps), so a worker can re-derive it. Raises ValueError (pydantic, VariantError) or
    yaml.YAMLError."""
    base = AgentDefinition.model_validate(yaml.safe_load(agent_yaml))
    if base.components:
        base = apply_components(base, components)
    return apply_overrides(apply_variant(base, variant), parse_overrides(overlay) if overlay else None)


def agent_problem(pinned: "PinnedDefinition") -> str | None:
    """Why the pinned effective agent does not follow from (agent.yaml bytes, variant, overlay), or None.
    The digest already covers every byte; this catches an `agent` swapped for one the bytes do not produce,
    for base, variant and overlay runs alike."""
    try:
        effective = derive_agent(pinned.definition_bytes, pinned.variant, pinned.overrides_bytes, pinned.components)
    except (yaml.YAMLError, ValueError):  # pydantic's errors and VariantError are ValueErrors
        return "agent_unreadable"
    if effective.model_dump(mode="json") != pinned.agent.model_dump(mode="json"):
        return "agent_mismatch"
    return None


def parse_mcp_ref(ref: str) -> tuple[str, str]:
    """ "<id>@<version>" -> (id, version); ValueError otherwise."""
    server_id, sep, version = ref.partition("@")
    if not sep or not server_id or not version or "@" in version:
        raise ValueError(f"MCP server reference must be <id>@<version>: {ref}")
    return server_id, version


def mcp_ref_problem(agent: AgentDefinition, manifests: list[McpServerManifest]) -> str | None:
    """Why `manifests` do not satisfy the agent's references and permissions, or None."""
    try:
        refs = [parse_mcp_ref(r) for r in agent.mcp_servers]
    except ValueError:
        return "invalid_mcp_reference"
    if refs != [(m.id, m.version) for m in manifests]:
        return "mcp_reference_mismatch"
    if any(m.network != "none" for m in manifests) and not agent.permissions.network_open:
        return "network_not_permitted"
    return None


class _GitSource:
    """Definition files read from one commit's object store instead of the working tree."""

    def __init__(
        self, repo: GitRepo, sha: str, agents: str, sandboxes: str | None, mcps: str | None, project_prefix: str = ""
    ):
        self.repo, self.sha = repo, sha
        self.project_prefix = project_prefix  # the project folder inside the repository, "" or "dir/"
        self._prefix = {"agents": agents, "sandboxes": sandboxes, "mcps": mcps}

    def _read(self, kind: str, rel: str) -> bytes | None:
        prefix = self._prefix[kind]
        if prefix is None:
            return None
        try:
            return self.repo.read_blob(self.sha, f"{prefix}/{safe_relpath(rel)}" if prefix else safe_relpath(rel))
        except (GitError, ValueError) as exc:
            raise ResolveError(f"Cannot read {rel} at {self.sha[:12]}: {exc}") from None

    def agent(
        self, agent_id: str, names_for, check_tools, variant: str | None = None, overrides: Variant | None = None
    ) -> tuple[AgentDefinition, list[tuple[str, bytes]], ComponentSet]:
        if not agent_id or not set(agent_id) <= _ID_CHARS:
            raise ResolveError(f"Unknown agent: {agent_id}")
        raw = self._read("agents", f"{agent_id}/agent.yaml")
        if raw is None:
            raise ResolveError(f"Unknown agent: {agent_id} at {self.sha[:12]}")
        try:
            agent = AgentDefinition.model_validate(yaml.safe_load(raw))
        except (yaml.YAMLError, ValidationError):
            raise ResolveError(f"Agent definition unreadable or invalid at {self.sha[:12]}: {agent_id}") from None
        if agent.id != agent_id:
            raise ResolveError(f"Unknown agent: {agent_id} at {self.sha[:12]}")
        cset = ComponentSet()
        if agent.components:
            cset = self._components(agent, variant)
            agent = apply_components(agent, cset.records)
        try:
            agent = apply_overrides(apply_variant(agent, variant), overrides)
        except VariantError as exc:
            raise VariantRefused(exc) from None
        check_tools(agent)
        parts = [("agent.yaml", raw)]
        for name in names_for(agent)[1:]:
            if name in cset.files:  # a component's file, from the same commit
                parts.append((name, cset.files[name]))
                continue
            data = None
            with contextlib.suppress(ResolveError):
                data = self._read("agents", f"{agent_id}/{name}")
            if data is None:
                raise ResolveError(f"Agent file missing or outside the agent directory: {name}")
            parts.append((name, data))
        known = {n for n, _ in parts}
        parts.extend((n, d) for n, d in sorted(cset.files.items()) if n not in known)
        return agent, parts, cset

    def _components(self, agent: AgentDefinition, variant: str | None) -> ComponentSet:
        """The agent's components as of this commit: their folders and `maef.lock` are read from the commit's object
        store into a scratch folder, and each reference resolves to exactly its locked digest. A lock that is
        missing or stale at the commit, or a locked digest the commit does not hold, is refused: nothing is read
        from the working tree, so the same revision always gives the same definition."""
        from . import lockfile  # lockfile imports this module

        try:
            selected = selected_components(agent, variant)
        except VariantError as exc:
            raise VariantRefused(exc) from None
        wanted = [*SEARCH_DIRS, lockfile.LOCK_FILE]
        for ref in selected:
            if parse_ref(ref) is None:  # a path reference: a project folder outside the search path
                try:
                    wanted.append(safe_relpath(ref))
                except ValueError:
                    raise ResolveError(f"Component: bad component path: {ref[:80]!r}") from None
        prefix = self.project_prefix
        try:
            present = run_git(
                self.repo.root, "ls-tree", "--name-only", self.sha, "--", *[prefix + n for n in wanted]
            ).split(b"\n")
            specs = [n.decode() for n in present if n]
            archive = run_git(self.repo.root, "archive", "--format=tar", self.sha, "--", *specs, timeout=120)
        except GitError as exc:
            raise ResolveError(f"Cannot read the components at {self.sha[:12]}: {exc}") from None
        with tempfile.TemporaryDirectory(prefix=".maef-components-") as scratch:
            tmp = Path(scratch)
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                for member in tar:
                    handle = tar.extractfile(member) if member.isreg() else None
                    if handle is None:  # a symlink or special file never enters the scratch tree
                        continue
                    try:
                        rel = safe_relpath(member.name.removeprefix(prefix))
                    except ValueError:
                        continue
                    target = tmp / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(handle.read())
            try:
                pins = lockfile.pins_for(tmp, agent, variant)
            except lockfile.LockError as exc:
                raise PinRefused(f"At {self.sha[:12]}: {exc.message}") from None
            try:
                return resolve_components(selected, tmp, pins)
            except PinMismatch as exc:
                raise PinRefused(f"Component at {self.sha[:12]}: {exc}") from None
            except ComponentError as exc:
                raise ResolveError(f"Component at {self.sha[:12]}: {exc}") from None

    def sandbox(self, profile_id: str) -> bytes | None:
        if not profile_id or not set(profile_id) <= _ID_CHARS:
            return None
        return self._read("sandboxes", f"{profile_id}.yaml")

    def mcp(self, server_id: str) -> tuple[McpServerManifest, bytes] | None:
        if not server_id or not set(server_id) <= _ID_CHARS:
            return None
        data = self._read("mcps", f"{server_id}.yaml")
        if data is None:
            return None
        manifest = McpServerRegistry._parse(data)
        return (manifest, data) if manifest.id == server_id else None


class Definitions:
    def __init__(
        self,
        agents: AgentRegistry,
        profiles: ModelProfileRegistry,
        sandboxes: SandboxProfileRegistry | None = None,
        mcps: McpServerRegistry | None = None,
        repo_root: Path | None = None,
    ):
        self.agents = agents
        self.profiles = profiles
        self.sandboxes = sandboxes
        self.mcps = mcps
        # Where git objects are read for a pinned revision; by convention the parent of `agents/`.
        self.repo_root = Path(repo_root) if repo_root is not None else agents.root.parent

    def _git_source(self, revision: str) -> _GitSource:
        """Resolve `revision` (sha, branch or tag) now; ResolveError if it names no commit."""
        try:
            repo = GitRepo(self.repo_root)
            top = repo.toplevel()
            sha = repo.resolve_revision(revision)

            def prefix(root: Path | None) -> str | None:
                return None if root is None else (root.relative_to(top).as_posix() if root != top else "")

            return _GitSource(
                repo,
                sha,
                prefix(self.agents.root) or "",
                prefix(self.sandboxes.root) if self.sandboxes else None,
                prefix(self.mcps.root) if self.mcps else None,
                "" if self.repo_root.resolve() == top else self.repo_root.resolve().relative_to(top).as_posix() + "/",
            )
        except (GitError, ValueError) as exc:
            raise ResolveError(f"Unknown revision: {revision[:80]} ({exc})") from None

    def _pin_mcp(
        self,
        agent: AgentDefinition,
        src: _GitSource | None = None,
        extra: Mapping[str, tuple[McpServerManifest, bytes]] | None = None,
    ) -> tuple[list[McpServerManifest], dict[str, bytes]]:
        manifests: list[McpServerManifest] = []
        raw: dict[str, bytes] = {}
        for ref in agent.mcp_servers:
            try:
                server_id, version = parse_mcp_ref(ref)
            except ValueError as exc:
                raise ResolveError(str(exc)) from None
            if server_id in raw:
                raise ResolveError(f"MCP server listed twice: {server_id}")
            try:
                if extra and server_id in extra:
                    loaded = extra[server_id]
                elif src is not None:
                    loaded = src.mcp(server_id)
                else:
                    loaded = self.mcps.load(server_id) if self.mcps is not None else None
            except (
                OSError,
                ValueError,
                yaml.YAMLError,
            ):  # unreadable, bad YAML or invalid manifest (pydantic errors are ValueErrors)
                raise ResolveError(f"MCP server manifest unreadable or invalid: {server_id}") from None
            if loaded is None:
                raise ResolveError(f"MCP server not found: {server_id}")
            manifest, data = loaded
            if manifest.version != version:
                raise ResolveError(f"MCP server {server_id} is version {manifest.version}, agent requires {version}")
            manifests.append(manifest)
            raw[server_id] = data
        problem = mcp_ref_problem(agent, manifests)
        if problem == "network_not_permitted":
            raise ResolveError(
                "MCP server needs network access (allowlist or open) "
                "but the agent does not set permissions.network_open"
            )
        return manifests, raw

    def _pin_sandbox(
        self,
        profile_id: str,
        required: bool,
        src: _GitSource | None = None,
        extra: tuple[SandboxProfile, bytes] | None = None,
    ) -> tuple[SandboxProfile | None, str | None]:
        if extra is not None and extra[0].id == profile_id:  # a sandbox-profile component the agent lists
            return extra[0], hashlib.sha256(extra[1]).hexdigest()
        try:
            if src is not None:
                data = src.sandbox(profile_id)
                if data is None:
                    raise ResolveError(f"Sandbox profile not found: {profile_id}")
                if SandboxProfile.model_validate(yaml.safe_load(data)).id != profile_id:
                    raise ResolveError(f"Sandbox profile not found: {profile_id}")
            else:
                if self.sandboxes is None or self.sandboxes.get_profile(profile_id) is None:
                    raise ResolveError(f"Sandbox profile not found: {profile_id}")
                data = (self.sandboxes.root / f"{profile_id}.yaml").read_bytes()
            return SandboxProfile.model_validate(yaml.safe_load(data)), hashlib.sha256(data).hexdigest()
        except (ResolveError, OSError, yaml.YAMLError, ValidationError) as exc:
            if required:
                if isinstance(exc, ResolveError):
                    raise
                raise ResolveError(f"Sandbox profile unreadable or invalid: {profile_id}") from None
            return None, None

    def resolve_profile(self, profile_id: str) -> tuple[ModelEndpointProfile, bytes, str]:
        """A model profile pinned to its exact bytes: (profile, bytes, sha256 hex digest)."""
        if self.profiles.get_profile(profile_id) is None:
            raise ResolveError(f"Model profile not found: {profile_id}")
        try:
            data = (self.profiles.root / f"{profile_id}.yaml").read_bytes()
            profile = ModelEndpointProfile.model_validate(yaml.safe_load(data))
        except (OSError, yaml.YAMLError, ValidationError):
            raise ResolveError(f"Model profile unreadable or invalid: {profile_id}") from None
        return profile, data, hashlib.sha256(data).hexdigest()

    def resolve(
        self,
        agent_ref: str,
        revision: str | None = None,
        overrides: Variant | None = None,
        pins: Mapping[str, str] | None = None,
    ) -> PinnedDefinition:
        """Pin an agent, or a variant of one (`agent@variant`). With `revision` (40-hex sha, branch or
        tag), every definition file comes from that commit's object store, `git_rev` is the commit and
        `dirty` is False; model profiles stay local. `overrides` is an inline overlay applied after the variant,
        with the same rules (an experiment arm's `overrides`); its canonical JSON is pinned and digested.
        `pins` (component reference as written -> locked digest, from maef.lock) makes the agent's components resolve
        to exactly those digests; content that differs is PinRefused."""
        try:
            agent_id, variant = split_ref(agent_ref)
        except VariantError as exc:
            raise VariantRefused(exc) from None
        src = self._git_source(revision) if revision is not None else None
        cset = ComponentSet()
        if src is None:
            agent = self.agents.get_agent(agent_id)
            if agent is None:
                raise ResolveError(f"Unknown agent: {agent_id}")
            # The variant selects which components resolve (it can drop a plugin, an ablation); the merge
            # then happens before the variant is applied, so a variant still edits what components add.
            try:
                selected = selected_components(agent, variant)
            except VariantError as exc:
                raise VariantRefused(exc) from None
            if selected:
                try:
                    cset = resolve_components(selected, self.repo_root, pins)
                except PinMismatch as exc:
                    raise PinRefused(f"Component: {exc}") from None
                except ComponentError as exc:
                    raise ResolveError(f"Component: {exc}") from None
                agent = apply_components(agent, cset.records)
            try:
                agent = apply_overrides(apply_variant(agent, variant), overrides)
            except VariantError as exc:
                raise VariantRefused(exc) from None

        def check_tools(a: AgentDefinition) -> None:
            for tool in a.tools:
                if tool not in BUILTIN_TOOL_NAMES:
                    raise ResolveError(f"Unknown tool: {tool}")

        def names_for(a: AgentDefinition) -> list[str]:
            return ["agent.yaml", a.instructions, *sorted(a.skills)]

        parts: list[tuple[str, bytes]] = []
        if src is not None:
            agent, parts, cset = src.agent(agent_id, names_for, check_tools, variant, overrides)
        else:
            check_tools(agent)
            # Only files inside the agent directory may be pinned; symlinks could escape it.
            base = (self.agents.root / agent_id).resolve()
            names = names_for(agent)
            for name in names:
                if name in cset.files:  # a component's file, already read and digested as part of the component
                    parts.append((name, cset.files[name]))
                    continue
                path = base / name
                if path.is_symlink() or not path.resolve().is_relative_to(base) or not path.is_file():
                    raise ResolveError(f"Agent file missing or outside the agent directory: {name}")
                parts.append((name, path.read_bytes()))
            # The rest of each component (scripts, plugin files) is pinned too, so the digest covers all of it.
            parts.extend((n, d) for n, d in sorted(cset.files.items()) if n not in names)
        try:
            instructions = dict(parts)[agent.instructions].decode("utf-8")
        except UnicodeDecodeError:
            raise ResolveError(f"Instructions are not valid UTF-8: {agent.instructions}") from None

        if problems := [*tool_limit_problems(agent.runtime.tool_limits), *skills_inline_problems(agent, dict(parts))]:
            raise ResolveError("; ".join(problems))

        profile_id = agent.runtime.model_profile
        if cset.model_profile is not None and cset.model_profile[0].id == profile_id:
            profile, profile_bytes = cset.model_profile
        else:
            if self.profiles.get_profile(profile_id) is None:
                raise ResolveError(f"Model profile not found: {profile_id}")
            try:
                profile_bytes = (self.profiles.root / f"{profile_id}.yaml").read_bytes()
                profile = ModelEndpointProfile.model_validate(yaml.safe_load(profile_bytes))
            except (OSError, yaml.YAMLError, ValidationError):
                raise ResolveError(f"Model profile unreadable or invalid: {profile_id}") from None

        if problems := settings_problems(profile, agent.runtime.model):
            raise ResolveError("; ".join(problems))

        sandbox, sandbox_digest = self._pin_sandbox(
            agent.runtime.sandbox_profile,
            required=any(t in SANDBOXED_TOOLS for t in agent.tools),
            src=src,
            extra=cset.sandbox_profile,
        )

        listed = {m.split("@")[0] for m in agent.mcp_servers}
        from_components = {k: v for k, v in cset.mcp.items() if k in listed}
        mcp_manifests, mcp_raw = (
            self._pin_mcp(agent, src, from_components) if from_components else self._pin_mcp(agent, src)
        )

        if src is None:
            # Dirty covers everything pinned from the working tree: the agent directory plus the
            # MCP manifests and sandbox profile it references (model profiles are local, not in git).
            specs = ["."]
            if self.mcps is not None:
                specs += [str(self.mcps.root / f"{sid}.yaml") for sid in sorted(mcp_raw or {})]
            specs += [str(self.repo_root / r.path) for r in cset.records if r.path is not None]
            if sandbox is not None and self.sandboxes is not None:
                specs.append(str(self.sandboxes.root / f"{agent.runtime.sandbox_profile}.yaml"))
            status = _git(base, "status", "--porcelain", "--", *specs)
            git_rev, dirty = (
                _git(base, "rev-parse", "HEAD"),
                status is None or status != "",
            )  # unknown git state counts as dirty
        else:
            git_rev, dirty = src.sha, False
        files = {n: d for n, d in parts if n != "agent.yaml"}
        agent_yaml = dict(parts)["agent.yaml"]
        overlay = overrides_bytes(overrides) if overrides is not None else b""
        return PinnedDefinition(
            agent=agent,
            profile=profile,
            instructions=instructions,
            files=files,
            definition_bytes=agent_yaml,
            variant=variant,
            overrides_bytes=overlay,
            git_rev=git_rev,
            dirty=dirty,
            definition_digest=compute_definition_digest(agent_yaml, files, mcp_raw, variant, overlay),
            profile_digest=hashlib.sha256(profile_bytes).hexdigest(),
            sandbox=sandbox,
            sandbox_digest=sandbox_digest,
            mcp_servers=mcp_manifests,
            mcp_bytes=mcp_raw,
            components=cset.records,
        )
