"""Components: versioned, content-addressed pieces an agent is composed of (maef#475, A.1).

A component is a folder with a `component.yaml` (`kind`, `name`, `version`, `description`) and its files. Six kinds:
skill, prompt, plugin (directory kinds, digested as a tree) and mcp-server, model-profile, sandbox-profile (YAML
kinds, digested as canonical JSON of the validated model). See docs/COMPONENTS.md for the format, the digest
definitions, the search path and the reference syntax. Pure: reads local files only, no network, no git.

Identity is the digest. `name@version` is a label; two components with the same kind, name and version but a
different digest are refused (a version is immutable).
"""

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .models import AgentDefinition, McpServerManifest, ModelEndpointProfile, SandboxProfile

KINDS = ("skill", "prompt", "plugin", "mcp-server", "model-profile", "sandbox-profile")
YAML_KINDS = ("mcp-server", "model-profile", "sandbox-profile")
MANIFEST_FILE = "component.yaml"
TREE_DIGEST_VERSION = "maef tree digest v1"

# Limits on what is read: a component is small text, and a reference must not turn into a disk or memory bomb.
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_FILES = 2000

NAME_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
_NAME = re.compile(NAME_PATTERN)
_SEMVER_PATTERN = (
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?(\+[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$"
)
_SEMVER = re.compile(_SEMVER_PATTERN)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_REF = re.compile(r"^(" + "|".join(KINDS) + r")/([^@/]+)@(.+)$")
_CONSTRAINT = re.compile(r"^([\^~])(\d+)(?:\.(\d+))?(?:\.(\d+))?$")
# Directories searched for components, relative to the project root (see docs/COMPONENTS.md).
SEARCH_DIRS = ("components", "skills", "prompts", "plugins", "mcp-servers", "model-profiles", "sandbox-profiles")
_COMPONENTS_DEPTH = 3


class ComponentError(ValueError):
    """A component cannot be read, validated or resolved."""


class PinMismatch(ComponentError):
    """A reference was resolved against a pinned digest (maef.lock) and the local content is not that digest."""


# `kind/name@champion`: a label that is neither a version, a constraint nor a digest. Parsed, never resolved (A.6).
_ALIAS = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")


def is_alias(constraint: str) -> bool:
    return bool(_ALIAS.fullmatch(constraint)) and not _SEMVER.fullmatch(constraint)


# --- schemas (exported to schemas/component-<kind>.schema.json) ---


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME_PATTERN, max_length=64)
    version: str = Field(pattern=_SEMVER_PATTERN)
    description: str = Field(min_length=1, max_length=1024)


class SkillComponent(_Manifest):
    """`component.yaml` of a skill: an agentskills.io skill directory (SKILL.md plus optional files)."""

    kind: Literal["skill"]


class PromptComponent(_Manifest):
    """`component.yaml` of a prompt: agent instructions, in `prompt.md` beside it."""

    kind: Literal["prompt"]


class PluginComponent(_Manifest):
    """`component.yaml` of a plugin: a Claude Code plugin directory with `.claude-plugin/plugin.json`."""

    kind: Literal["plugin"]


class McpServerComponent(_Manifest):
    """`component.yaml` of an MCP server: the manifest is `mcp-server.yaml` beside it; its `id` is the name."""

    kind: Literal["mcp-server"]


class ModelProfileComponent(_Manifest):
    """`component.yaml` of a model profile: the profile is `model-profile.yaml` beside it; its `id` is the name."""

    kind: Literal["model-profile"]


class SandboxProfileComponent(_Manifest):
    """`component.yaml` of a sandbox profile: the profile is `sandbox-profile.yaml` beside it; its `id` is the name."""

    kind: Literal["sandbox-profile"]


class SkillFrontmatter(BaseModel):
    """The frontmatter of `SKILL.md` (agentskills.io): other keys are allowed."""

    model_config = ConfigDict(extra="allow")
    name: str = Field(pattern=NAME_PATTERN, max_length=64)
    description: str = Field(min_length=1, max_length=1024)


COMPONENT_MODELS: dict[str, type[BaseModel]] = {
    "component-skill": SkillComponent,
    "component-prompt": PromptComponent,
    "component-plugin": PluginComponent,
    "component-mcp-server": McpServerComponent,
    "component-model-profile": ModelProfileComponent,
    "component-sandbox-profile": SandboxProfileComponent,
    "skill-frontmatter": SkillFrontmatter,
}
_MANIFESTS: dict[str, type[_Manifest]] = {
    "skill": SkillComponent,
    "prompt": PromptComponent,
    "plugin": PluginComponent,
    "mcp-server": McpServerComponent,
    "model-profile": ModelProfileComponent,
    "sandbox-profile": SandboxProfileComponent,
}
_PAYLOAD_MODELS: dict[str, type[BaseModel]] = {
    "mcp-server": McpServerManifest,
    "model-profile": ModelEndpointProfile,
    "sandbox-profile": SandboxProfile,
}


# --- the tree digest ("maef tree digest v1") ---


def normalise(data: bytes) -> bytes:
    """Text files (valid UTF-8, no NUL byte) get CRLF replaced by LF; anything else is binary and is returned as is.
    A lone CR is kept."""
    if b"\0" in data:
        return data
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    return data.replace(b"\r\n", b"\n")


def tree_digest(files: Mapping[str, bytes]) -> str:
    """`sha256:<hex>` over the lines `<path>\\0<size>\\0<sha256 hex of file>\\n`, sorted by the UTF-8 bytes of the
    path, `/` separators. Size and hash are of the normalised content (see `normalise`). Mtimes, modes and owners
    are not inputs, and the order the files were created in does not matter."""
    lines = []
    for path in sorted(files, key=lambda p: p.encode("utf-8")):
        content = normalise(files[path])
        lines.append(f"{path}\0{len(content)}\0{hashlib.sha256(content).hexdigest()}\n".encode())
    return "sha256:" + hashlib.sha256(b"".join(lines)).hexdigest()


def model_digest(model: BaseModel) -> str:
    """`sha256:<hex>` of `canonical_json` of the validated model (the digest of the YAML kinds)."""
    from .manifest import canonical_json  # manifest imports definitions, which imports this module

    return "sha256:" + hashlib.sha256(canonical_json(model.model_dump(mode="json"))).hexdigest()


# --- semver and constraints ---


def parse_semver(version: str) -> tuple[int, int, int, tuple]:
    m = _SEMVER.fullmatch(version)
    if not m:
        raise ComponentError(f"not a semantic version (MAJOR.MINOR.PATCH): {version!r}")
    pre = m.group(4)
    # A release sorts above its pre-releases; identifiers compare numerically when both are numbers.
    key: tuple = (
        (1,) if pre is None else (0, *((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre[1:].split(".")))
    )
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), key


def satisfies(version: str, constraint: str) -> bool:
    """`1.2.3` is exact; `^1.2.3` allows >=1.2.3 below the next major (below the next minor when the major is 0,
    exactly the version when major and minor are 0); `~1.2.3` allows >=1.2.3 below the next minor. A missing minor
    or patch counts as 0."""
    if _SEMVER.fullmatch(constraint):
        return parse_semver(version) == parse_semver(constraint)
    m = _CONSTRAINT.fullmatch(constraint)
    if not m:
        raise ComponentError(f"bad version constraint {constraint!r}: use 1.2.3, ^1.2.3 or ~1.2.3")
    op = m.group(1)
    low = (int(m.group(2)), int(m.group(3) or 0), int(m.group(4) or 0))
    got = parse_semver(version)
    if (got[:3], got[3]) < (low, (1,)):
        return False
    if op == "~":
        return got[:3] < (low[0], low[1] + 1, 0)
    if low[0] > 0:
        return got[:3] < (low[0] + 1, 0, 0)
    if low[1] > 0:
        return got[:3] < (0, low[1] + 1, 0)
    return got[:3] == low


# --- loading one component ---


@dataclass
class LoadedComponent:
    kind: str
    name: str
    version: str
    description: str
    digest: str
    path: Path  # absolute folder
    files: dict[str, bytes] = field(repr=False)  # folder-relative path -> raw bytes
    payload: bytes = field(default=b"", repr=False)  # YAML kinds: the payload file's raw bytes
    entry: str = ""  # YAML kinds: the id the payload carries (== name); skills and prompts: the entry file


class ResolvedComponent(BaseModel):
    """A component an agent uses, as recorded in the run manifest. `source` is the reference as written in
    agent.yaml; `path` is the project-relative folder it was read from. `provides` says what it contributed
    (see `apply_components`)."""

    model_config = ConfigDict(frozen=True)
    kind: str
    name: str
    version: str
    digest: str
    source: str
    path: str | None = None
    provides: str = ""
    # What a plugin contributes, in its own order: `skill:<virtual path>`, `mcp:<id>@<version>`,
    # `prompt:<virtual path>`, `hooks`. Empty for every other kind, so other records are unchanged.
    contributes: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)


def _read_tree(root: Path) -> tuple[dict[str, bytes], list[str]]:
    """Every file below `root` by relative path, and the problems found. Symlinks, oversized and too many files
    are refused; a `.git` directory is skipped."""
    files: dict[str, bytes] = {}
    problems: list[str] = []
    total = 0

    def walk(directory: Path, prefix: str) -> None:
        nonlocal total
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name.encode("utf-8", "surrogateescape"))
        except OSError as exc:
            problems.append(f"cannot read {prefix or '.'}: {exc.strerror}")
            return
        for entry in entries:
            rel = prefix + entry.name
            if entry.is_symlink():
                problems.append(f"{rel}: symlinks are not allowed in a component")
            elif entry.is_dir(follow_symlinks=False):
                if entry.name != ".git":
                    walk(Path(entry.path), rel + "/")
            elif entry.is_file(follow_symlinks=False):
                if any(ord(c) < 32 or c == "\\" for c in rel):
                    problems.append(f"{rel!r}: control characters and backslashes are not allowed in a path")
                    continue
                if len(files) >= MAX_FILES:
                    problems.append(f"more than {MAX_FILES} files")
                    return
                size = entry.stat(follow_symlinks=False).st_size
                total += size
                if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                    problems.append(
                        f"{rel}: too large (limits: {MAX_FILE_BYTES} bytes a file, {MAX_TOTAL_BYTES} in all)"
                    )
                    continue
                try:
                    files[rel] = Path(entry.path).read_bytes()
                except OSError as exc:
                    problems.append(f"{rel}: cannot read: {exc.strerror}")
            else:
                problems.append(f"{rel}: not a regular file")

    walk(root, "")
    return files, problems


def _frontmatter(text: str) -> dict[str, Any] | None:
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            data = yaml.safe_load("\n".join(lines[1:i]))
            return data if isinstance(data, dict) else None
    return None


def _yaml(data: bytes) -> Any:
    return yaml.safe_load(data.decode("utf-8"))


def _problem_text(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['msg']}" for e in exc.errors())
    return str(exc)


def inspect_component(path: Path | str) -> tuple[LoadedComponent | None, list[str]]:
    """Read and validate the component folder at `path`: (component, problems). The component is None when the
    folder cannot be digested at all; it can be set with problems (a lint finding, not a failure to read)."""
    root = Path(path)
    if root.is_symlink() or not root.is_dir():
        return None, [f"{root}: not a component folder"]
    files, problems = _read_tree(root)
    raw = files.get(MANIFEST_FILE)
    if raw is None:
        return None, [*problems, f"{MANIFEST_FILE} is missing"]
    try:
        doc = _yaml(raw)
        if not isinstance(doc, dict) or doc.get("kind") not in KINDS:
            return None, [*problems, f"{MANIFEST_FILE}: kind must be one of {', '.join(KINDS)}"]
        meta = _MANIFESTS[doc["kind"]].model_validate(doc)
    except (yaml.YAMLError, UnicodeDecodeError, ValidationError) as exc:
        return None, [*problems, f"{MANIFEST_FILE}: {_problem_text(exc)}"]
    kind: str = doc["kind"]
    entry, payload = "", b""
    if kind in YAML_KINDS:
        payload = files.get(f"{kind}.yaml", b"")
        if not payload:
            return None, [*problems, f"{kind}.yaml is missing"]
        try:
            model = _PAYLOAD_MODELS[kind].model_validate(_yaml(payload))
        except (yaml.YAMLError, UnicodeDecodeError, ValidationError) as exc:
            return None, [*problems, f"{kind}.yaml: {_problem_text(exc)}"]
        entry = str(getattr(model, "id"))  # noqa: B009  every payload model has an id
        if entry != meta.name:
            problems.append(f"{kind}.yaml: id {entry!r} must equal the component name {meta.name!r}")
        if kind == "mcp-server" and getattr(model, "version") != meta.version:  # noqa: B009
            problems.append(f"mcp-server.yaml: version {getattr(model, 'version')!r} must equal {meta.version!r}")  # noqa: B009
        digest = model_digest(model)
    else:
        digest = tree_digest(files)
        if kind == "skill":
            entry = "SKILL.md"
            problems += _skill_problems(files, meta.name, root.name)
        elif kind == "prompt":
            entry = "prompt.md"
            try:
                files[entry].decode("utf-8")
            except KeyError:
                problems.append("prompt.md is missing")
            except UnicodeDecodeError:
                problems.append("prompt.md is not valid UTF-8")
        else:
            problems += _plugin_problems(files)
    found = LoadedComponent(kind, meta.name, meta.version, meta.description, digest, root, files, payload, entry)
    return found, problems


def _skill_problems(files: Mapping[str, bytes], name: str, folder: str) -> list[str]:
    raw = files.get("SKILL.md")
    if raw is None:
        return ["SKILL.md is missing"]
    try:
        front = _frontmatter(normalise(raw).decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        front = None
    if front is None:
        return ["SKILL.md: needs YAML frontmatter (--- ... ---) with name and description"]
    try:
        skill = SkillFrontmatter.model_validate(front)
    except ValidationError as exc:
        return [f"SKILL.md frontmatter: {_problem_text(exc)} (name: lowercase letters, digits, single hyphens, max 64)"]
    out = []
    if skill.name != folder:
        out.append(f"SKILL.md: name {skill.name!r} must match the directory name {folder!r}")
    if skill.name != name:
        out.append(f"SKILL.md: name {skill.name!r} must match the component name {name!r}")
    return out


def _plugin_problems(files: Mapping[str, bytes]) -> list[str]:
    raw = files.get(".claude-plugin/plugin.json")
    if raw is None:
        return [".claude-plugin/plugin.json is missing"]
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return [".claude-plugin/plugin.json: not valid JSON"]
    if not isinstance(doc, dict) or not isinstance(doc.get("name"), str) or not doc["name"].strip():
        return [".claude-plugin/plugin.json: needs a non-empty string `name`"]
    return []


def load_component(path: Path | str) -> LoadedComponent:
    """The component at `path`; ComponentError with every problem when it is invalid."""
    found, problems = inspect_component(path)
    if found is None or problems:
        raise ComponentError(f"{path}: " + "; ".join(problems))
    return found


# --- the search path and references ---


def find_component_dirs(root: Path) -> list[Path]:
    """Component folders under the project's search path, sorted: `components/` down to depth 3, and the
    folders directly under the conventional directories (`skills/`, `prompts/`, `plugins/`, `mcp-servers/`,
    `model-profiles/`, `sandbox-profiles/`). A folder is a component when it holds a `component.yaml`."""
    out: set[Path] = set()

    def scan(directory: Path, depth: int) -> None:
        try:
            children = sorted(c for c in directory.iterdir() if c.is_dir() and not c.is_symlink())
        except OSError:
            return
        for child in children:
            if (child / MANIFEST_FILE).is_file():
                out.add(child)
            elif depth < _COMPONENTS_DEPTH and child.name != ".git":
                scan(child, depth + 1)

    for name in SEARCH_DIRS:
        base = root / name
        if base.is_dir() and not base.is_symlink():
            scan(base, 1 if name == "components" else _COMPONENTS_DEPTH)
    return sorted(out)


def parse_ref(ref: str) -> tuple[str, str, str] | None:
    """`kind/name@constraint` -> (kind, name, constraint); None when `ref` is a path. The constraint is an exact
    version, `^x.y.z`, `~x.y.z`, `sha256:<hex>` or an alias label (`champion`; refused when resolved, A.6); anything
    else raises ComponentError."""
    m = _REF.fullmatch(ref)
    if not m:
        return None
    kind, name, constraint = m.groups()
    if not _NAME.fullmatch(name) or len(name) > 64:
        raise ComponentError(f"bad component name in {ref!r}")
    if is_alias(constraint) and not _DIGEST.fullmatch(constraint):
        return kind, name, constraint  # an alias: resolving it is refused in `ComponentIndex.lookup`
    if not (_DIGEST.fullmatch(constraint) or _SEMVER.fullmatch(constraint) or _CONSTRAINT.fullmatch(constraint)):
        raise ComponentError(f"bad version constraint in {ref!r}: use 1.2.3, ^1.2.3, ~1.2.3 or sha256:<hex>")
    return kind, name, constraint


def _inside(root: Path, rel: str) -> Path:
    """`root/rel` when it stays inside the project: no `..`, no symlink on the way, absolute only inside `root`."""
    if not rel or "\0" in rel or "\\" in rel:
        raise ComponentError(f"bad component path: {rel[:80]!r}")
    root = root.resolve()
    candidate = Path(rel)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(root)
        except ValueError:
            raise ComponentError(f"component path is outside the project: {rel}") from None
    if any(part == ".." for part in candidate.parts):
        raise ComponentError(f"component path may not contain '..': {rel}")
    current = root
    for part in candidate.parts:
        current = current / part
        if current.is_symlink():
            raise ComponentError(f"component path goes through a symlink: {rel}")
    if not current.resolve().is_relative_to(root):
        raise ComponentError(f"component path is outside the project: {rel}")
    return current


class ComponentIndex:
    """Every valid component on the search path, to answer `name@version` references and to check that a version
    names one content only."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.found: list[LoadedComponent] = []
        for directory in find_component_dirs(self.root):
            component, problems = inspect_component(directory)
            if component is not None and not problems:
                self.found.append(component)

    def conflicts(self, kind: str, name: str, version: str, digest: str) -> list[LoadedComponent]:
        return [c for c in self.found if (c.kind, c.name, c.version) == (kind, name, version) and c.digest != digest]

    def lookup(self, kind: str, name: str, constraint: str) -> LoadedComponent:
        if is_alias(constraint):
            raise ComponentError(
                f"{kind}/{name}@{constraint} is an alias; aliases arrive in A.6 (maef#480). "
                "Use a version, a ^ or ~ constraint or a sha256 digest"
            )
        same = [c for c in self.found if c.kind == kind and c.name == name]
        if _DIGEST.fullmatch(constraint):
            chosen = [c for c in same if c.digest == constraint]
        else:
            chosen = [c for c in same if satisfies(c.version, constraint)]
        if not chosen:
            have = ", ".join(sorted({f"{c.version} ({c.digest[:19]}...)" for c in same})) or "none"
            raise ComponentError(f"no component {kind}/{name}@{constraint} on the search path; found: {have}")
        best = max(chosen, key=lambda c: (*parse_semver(c.version)[:3], parse_semver(c.version)[3]))
        for other in chosen:
            if other.version == best.version and other.digest != best.digest:
                raise ComponentError(
                    f"{kind}/{name}@{best.version} has two different contents "
                    f"({self._rel(best)} and {self._rel(other)}): a version is immutable"
                )
        return best

    def _rel(self, c: LoadedComponent) -> str:
        return c.path.relative_to(self.root).as_posix() if c.path.is_relative_to(self.root) else str(c.path)


def resolve_ref(ref: str, root: Path, index: ComponentIndex | None = None, pin: str | None = None) -> LoadedComponent:
    """The component a reference in agent.yaml names. A path reference (anything that is not `kind/name@...`) is
    relative to the project root and may not leave it. With `pin` (a `sha256:` digest from maef.lock) only content
    with that digest is accepted: PinMismatch otherwise."""
    index = index if index is not None else ComponentIndex(root)
    parsed = parse_ref(ref)
    if pin is not None:
        try:
            loaded = load_component(_inside(root, ref)) if parsed is None else index.lookup(parsed[0], parsed[1], pin)
        except ComponentError as exc:
            raise PinMismatch(f"{ref}: nothing on the search path has the locked digest {pin[:19]}...: {exc}") from None
        if loaded.digest != pin:
            raise PinMismatch(f"{ref}: the content is {loaded.digest[:19]}..., the lock has {pin[:19]}...")
    else:
        loaded = load_component(_inside(root, ref)) if parsed is None else index.lookup(*parsed)
    if clash := index.conflicts(loaded.kind, loaded.name, loaded.version, loaded.digest):
        raise ComponentError(
            f"{loaded.kind}/{loaded.name}@{loaded.version} also exists with different content at "
            f"{index._rel(clash[0])}: a version is immutable"
        )
    return loaded


@dataclass
class ComponentSet:
    """What an agent's `components:` resolve to: the records for the manifest, and the bytes to pin."""

    records: list[ResolvedComponent] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)  # virtual agent-relative path -> bytes
    mcp: dict[str, tuple[McpServerManifest, bytes]] = field(default_factory=dict)
    model_profile: tuple[ModelEndpointProfile, bytes] | None = None
    sandbox_profile: tuple[SandboxProfile, bytes] | None = None
    plugin_skills: dict[str, str] = field(default_factory=dict)  # skill name -> the plugin that provides it


def virtual_dir(kind: str, name: str) -> str:
    return f"components/{kind}/{name}"


def _plugin_contributions(c: LoadedComponent, root: Path, out: ComponentSet) -> list[str]:
    """What a plugin gives the definition: `skill:<path>`, `mcp:<id>@<version>`, `prompt:<path>`, `hooks`.

    Refuses two plugins providing one skill name, an MCP server the project does not have (at another version,
    or at all), and two versions of one MCP server. A plugin never brings an unpinned image: it references the
    project's servers."""
    base = virtual_dir(c.kind, c.name)
    contributes: list[str] = []
    for rel in sorted(c.files):
        if rel.startswith("skills/") and rel.endswith("/SKILL.md"):
            name = rel.split("/")[1]
            if name in out.plugin_skills:
                raise ComponentError(
                    f"skill {name!r} is provided by two plugins ({out.plugin_skills[name]} and {c.name}): "
                    "remove it from one"
                )
            out.plugin_skills[name] = c.name
            contributes.append(f"skill:{base}/{rel}")
        elif rel.startswith("prompts/") and rel.endswith(".md"):
            contributes.append(f"prompt:{base}/{rel}")
        elif rel.startswith("mcp-servers/") and rel.endswith(".yaml"):
            manifest = McpServerManifest.model_validate(_yaml(c.files[rel]))
            declared = root / "mcp-servers" / f"{manifest.id}.yaml"
            if not declared.is_file():
                raise ComponentError(
                    f"plugin {c.name}: MCP server {manifest.id!r} is not in mcp-servers/ "
                    "(a plugin references project servers, it never brings its own image)"
                )
            known = McpServerManifest.model_validate(_yaml(declared.read_bytes()))
            if known.version != manifest.version:
                raise ComponentError(
                    f"plugin {c.name}: MCP server {manifest.id} is {manifest.version} here but "
                    f"{known.version} in the project"
                )
            held = out.mcp.get(manifest.id)
            if held is not None and held[0].version != known.version:
                raise ComponentError(f"MCP server {manifest.id} is provided at two versions")
            out.mcp[manifest.id] = (known, declared.read_bytes())
            contributes.append(f"mcp:{manifest.id}@{manifest.version}")
    if "hooks/hooks.json" in c.files:
        contributes.append("hooks")
    return contributes


def resolve_components(refs: Iterable[str], root: Path, pins: Mapping[str, str] | None = None) -> ComponentSet:
    """Resolve every reference to a component and gather what a run pins. Raises ComponentError for an unknown or
    ambiguous reference, an invalid component, a path outside the project, a version with two contents, two
    components of one kind and name, or more than one prompt, model profile or sandbox profile. `pins` maps a
    reference as written to the digest the lock holds for it: such a reference accepts only that content (PinMismatch)
    and ignores newer versions; a reference without a pin resolves to the newest local version that satisfies it."""
    root = Path(root).resolve()
    index = ComponentIndex(root)
    out = ComponentSet()
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        c = resolve_ref(ref, root, index, (pins or {}).get(ref))
        if (c.kind, c.name) in seen:
            raise ComponentError(f"component {c.kind}/{c.name} is referenced twice")
        seen.add((c.kind, c.name))
        base = virtual_dir(c.kind, c.name)
        provides = ""
        contributes: list[str] = []
        if c.kind in ("skill", "prompt", "plugin"):
            for rel, data in c.files.items():
                out.files[f"{base}/{rel}"] = data
            provides = f"{base}/{c.entry}" if c.entry else ""
            if c.kind == "plugin":
                contributes = _plugin_contributions(c, root, out)
                provides = "; ".join(contributes)
        elif c.kind == "mcp-server":
            manifest = McpServerManifest.model_validate(_yaml(c.payload))
            out.mcp[manifest.id] = (manifest, c.payload)
            provides = f"{manifest.id}@{manifest.version}"
        elif c.kind == "model-profile":
            out.model_profile = (ModelEndpointProfile.model_validate(_yaml(c.payload)), c.payload)
            provides = c.entry
        else:
            out.sandbox_profile = (SandboxProfile.model_validate(_yaml(c.payload)), c.payload)
            provides = c.entry
        rel_path = c.path.relative_to(root).as_posix() if c.path.is_relative_to(root) else None
        out.records.append(
            ResolvedComponent(
                kind=c.kind,
                name=c.name,
                version=c.version,
                digest=c.digest,
                source=ref,
                path=rel_path,
                provides=provides,
                contributes=contributes,
            )
        )
    for kind in ("prompt", "model-profile", "sandbox-profile"):
        if sum(r.kind == kind for r in out.records) > 1:
            raise ComponentError(f"an agent can use only one {kind} component")
    return out


def apply_components(agent: AgentDefinition, records: Iterable[ResolvedComponent]) -> AgentDefinition:
    """The effective definition: the agent plus what its components provide. Skills are appended to `skills`
    (their SKILL.md), a prompt replaces `instructions`, MCP servers are appended to `mcp_servers`, and a model or
    sandbox profile sets `runtime.model_profile` or `runtime.sandbox_profile`. Plugins add nothing to the
    definition; they are pinned and recorded. Applied before the variant, so a variant can edit the result.
    A pure function of (agent, records), so a worker can re-derive what the control plane pinned."""
    update: dict[str, Any] = {}
    skills, mcp = list(agent.skills), list(agent.mcp_servers)
    runtime: dict[str, Any] = {}
    for r in records:
        if r.kind == "skill" and r.provides not in skills:
            skills.append(r.provides)
        elif r.kind == "prompt":
            update["instructions"] = r.provides
        elif r.kind == "mcp-server" and r.provides not in mcp:
            mcp.append(r.provides)
        elif r.kind == "plugin":
            for entry in r.contributes:
                what, _, value = entry.partition(":")
                if what == "skill" and value not in skills:
                    skills.append(value)
                elif what == "mcp" and value not in mcp:
                    mcp.append(value)
                # `prompt` and `hooks` are recorded in `contributes`; the prompt merge comes with its own work.
        elif r.kind == "model-profile":
            runtime["model_profile"] = r.provides
        elif r.kind == "sandbox-profile":
            runtime["sandbox_profile"] = r.provides
    update.update(skills=skills, mcp_servers=mcp)
    if runtime:
        update["runtime"] = agent.runtime.model_copy(update=runtime)
    return agent.model_copy(update=update)


# --- linting a project ---


def lint_project(root: Path | str) -> list[tuple[str, str]]:
    """(project-relative path, message) for every invalid component folder under the search path, every version
    that has two contents, and every agent reference that does not resolve."""
    root = Path(root).resolve()
    out: list[tuple[str, str]] = []
    good: list[LoadedComponent] = []
    for directory in find_component_dirs(root):
        rel = directory.relative_to(root).as_posix()
        found, problems = inspect_component(directory)
        out += [(rel, p) for p in problems]
        if found is not None and not problems:
            good.append(found)
    index = ComponentIndex(root)
    reported: set[tuple[str, str, str]] = set()
    for c in good:
        key = (c.kind, c.name, c.version)
        if key not in reported and index.conflicts(*key, c.digest):
            reported.add(key)
            paths = ", ".join(sorted(index._rel(x) for x in good if (x.kind, x.name, x.version) == key))
            out.append(
                (
                    index._rel(c),
                    f"{c.kind}/{c.name}@{c.version} has different contents in {paths}: a version is immutable",
                )
            )
    agents = root / "agents"
    for agent_yaml in sorted(agents.glob("*/agent.yaml")) if agents.is_dir() else []:
        try:
            refs = (yaml.safe_load(agent_yaml.read_text(encoding="utf-8")) or {}).get("components") or []
            resolve_components([r for r in refs if isinstance(r, str)], root)
        except (OSError, yaml.YAMLError, AttributeError, ComponentError) as exc:
            if isinstance(exc, ComponentError):
                out.append((agent_yaml.relative_to(root).as_posix(), f"components: {exc}"))
    return sorted(out)


__all__ = [
    "COMPONENT_MODELS",
    "ComponentError",
    "ComponentIndex",
    "PinMismatch",
    "ResolvedComponent",
    "apply_components",
    "inspect_component",
    "lint_project",
    "load_component",
    "resolve_components",
    "tree_digest",
]


# --- importing a Claude Code plugin (2.9) ---


@dataclass
class ImportResult:
    name: str
    version: str
    dest: Path | None  # None on a dry run
    converted: list[str]  # what import made usable
    not_converted: list[str]  # one line each, with the reason


def import_plugin(
    source: Path | str,
    root: Path,
    *,
    name: str | None = None,
    version: str | None = None,
    maps: Mapping[str, str] | None = None,
    dry_run: bool = False,
) -> ImportResult:
    """Turn a Claude Code plugin folder into a MAEF plugin component under `root/plugins/<name>/`.

    Nothing is converted automatically except the folder itself and the skills inside it (they are already
    agentskills format). `.mcp.json` entries are listed as not converted - they are usually `npx`/`uvx` stdio
    commands, not pinned images - unless `maps` maps a server name to a project server `id@version`, in which case
    the project's own manifest is written into the plugin. Hooks, commands, agents and LSP/monitor entries are
    kept in the folder and listed. A plugin never brings an unpinned image or command.
    """
    import shutil

    source = Path(source).resolve()
    manifest_path = source / ".claude-plugin" / "plugin.json"
    if not manifest_path.is_file():
        raise ComponentError(f"{source}: not a Claude Code plugin (.claude-plugin/plugin.json is missing)")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ComponentError(f"{manifest_path}: {exc}") from None
    name = name or (manifest.get("name") if isinstance(manifest, dict) else None)
    if not name or not _NAME.fullmatch(str(name)):
        raise ComponentError(f"the plugin name {name!r} is not a component name (lowercase, hyphens); pass --name")
    version = version or (manifest.get("version") if isinstance(manifest, dict) else None)
    try:
        parse_semver(str(version))
    except ComponentError:
        raise ComponentError(
            f"the plugin version {version!r} is not a semantic version; pass --version MAJOR.MINOR.PATCH"
        ) from None
    dest = root / "plugins" / name
    if dest.exists():
        raise ComponentError(f"{dest} already exists: choose another --name or remove it")
    maps = dict(maps or {})
    converted: list[str] = []
    not_converted: list[str] = []
    for folder, reason in (
        ("hooks", "hooks: only the Claude Code harness runs them, in a sandbox"),
        ("commands", "commands are not applied by MAEF"),
        ("agents", "plugin agents are not applied by MAEF"),
    ):
        if (source / folder).is_dir():
            not_converted.append(f"{folder}/: {reason}")
    for key in ("lspServers", "monitors"):
        if isinstance(manifest, dict) and manifest.get(key):
            not_converted.append(f"{key}: not applied by MAEF")
    for rel in sorted(p for p in source.rglob("skills/*/SKILL.md")):
        converted.append(rel.relative_to(source).as_posix())
    server_files: dict[str, bytes] = {}
    servers: dict[str, Any] = {}
    mcp_path = source / ".mcp.json"
    if mcp_path.is_file():
        try:
            servers = json.loads(mcp_path.read_text(encoding="utf-8")).get("mcpServers") or {}
        except (OSError, ValueError):
            not_converted.append(".mcp.json: unreadable")
        for server in sorted(servers):
            mapped = maps.get(server)
            if mapped is None:
                not_converted.append(
                    f".mcp.json {server}: not converted (a command, not a pinned image); "
                    f"map it with --map {server}=<id>@<version>"
                )
                continue
            server_id, _, server_version = mapped.partition("@")
            declared = root / "mcp-servers" / f"{server_id}.yaml"
            if not declared.is_file():
                raise ComponentError(f"--map {server}={mapped}: no mcp-servers/{server_id}.yaml in the project")
            known = McpServerManifest.model_validate(_yaml(declared.read_bytes()))
            if known.version != server_version:
                raise ComponentError(f"--map {server}={mapped}: the project has {server_id}@{known.version}")
            server_files[f"mcp-servers/{server_id}.yaml"] = declared.read_bytes()
            converted.append(f".mcp.json {server} -> {mapped}")
    for extra in sorted(maps.keys() - set(servers)):
        not_converted.append(f"--map {extra}: no such server in .mcp.json")
    if not dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, dest, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        for rel, data in server_files.items():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        manifest_yaml = {
            "kind": "plugin",
            "name": name,
            "version": str(version),
            "description": str(manifest.get("description") or f"Imported from {source.name}."),
        }
        (dest / MANIFEST_FILE).write_text(yaml.safe_dump(manifest_yaml, sort_keys=False), encoding="utf-8")
    return ImportResult(
        name=name,
        version=str(version),
        dest=None if dry_run else dest,
        converted=converted,
        not_converted=not_converted,
    )
