"""Validate the definition files in a repository checkout (or a draft worktree).

Interface: `lint_repo(root, only_agent=None) -> list[Finding]`. Pure reads: no network, no git.
Checked: every `agents/*/agent.yaml` (schema, id matches directory, instruction/skill files exist inside
the agent directory, built-in tools, MCP references resolve to exact versions, network_open consistency,
sandbox profile), plus `sandbox-profiles/`, `mcp-servers/` and `model-profiles/` when present.
"""

from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ValidationError

from .components import lint_project
from .definitions import mcp_ref_problem, parse_mcp_ref
from .gitrepo import safe_relpath
from .model_settings import settings_problems
from .models import (
    AgentDefinition,
    McpServerManifest,
    ModelEndpointProfile,
    SandboxProfile,
)
from .tools import BUILTIN_TOOL_NAMES, SANDBOXED_TOOLS, tool_limit_problems
from .variants import VariantError, apply_variant


class Finding(BaseModel):
    path: str  # repository-relative, `/` separated
    message: str
    severity: Literal["error", "warning"] = "error"

    def __str__(self) -> str:
        return f"{self.path}: {'warning: ' if self.severity == 'warning' else ''}{self.message}"


def _load(path: Path, model: type[BaseModel], rel: str, out: list[Finding]):
    """Parse one YAML file into `model`, appending a finding per problem; None when unusable."""
    try:
        if path.is_symlink():
            raise ValueError("symlinks are not allowed")
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
        return model.model_validate(value)
    except ValidationError as exc:
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"])
            out.append(Finding(path=rel, message=f"{loc}: {err['msg']}" if loc else err["msg"]))
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
        out.append(Finding(path=rel, message=f"unreadable or invalid: {type(exc).__name__}"))
    return None


def _dir_files(root: Path, name: str) -> list[Path]:
    directory = root / name
    return sorted(directory.glob("*.yaml")) if directory.is_dir() else []


def _lint_files(root: Path, directory: str, model: type[BaseModel], out: list[Finding]) -> dict:
    loaded = {}
    for path in _dir_files(root, directory):
        rel = f"{directory}/{path.name}"
        item = _load(path, model, rel, out)
        if item is None:
            continue
        if item.id != path.stem:
            out.append(Finding(path=rel, message=f"id {item.id!r} does not match file name {path.stem!r}"))
        loaded[path.stem] = item
    return loaded


def _check_files_and_tools(agent: AgentDefinition, agent_dir: Path, rel: str, prefix: str, out: list[Finding]) -> None:
    """Instruction and skill files exist inside the agent directory; tools are built in. `prefix` is
    empty for the base agent and `variants.<name>: ` for a variant's effective definition."""
    rel_dir = f"agents/{agent_dir.name}"
    base = agent_dir.resolve()
    for name in (agent.instructions, *agent.skills):
        try:
            safe_relpath(name)
            path = base / name
            ok = not path.is_symlink() and path.resolve().is_relative_to(base) and path.is_file()
        except (ValueError, OSError):
            ok = False
        if not ok:
            out.append(Finding(path=rel, message=f"{prefix}file missing or outside the agent directory: {name}"))
        elif name == agent.instructions:
            try:
                path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                out.append(Finding(path=f"{rel_dir}/{name}", message=f"{prefix}instructions are not valid UTF-8"))
    if len(set(agent.skills)) != len(agent.skills):
        out.append(Finding(path=rel, message=f"{prefix}skills lists a file twice"))
    for problem in tool_limit_problems(agent.runtime.tool_limits):
        out.append(Finding(path=rel, message=f"{prefix}{problem}"))
    if agent.runtime.skills_mode == "inline":
        for name in sorted(agent.skills):
            try:
                (base / name).read_text(encoding="utf-8")
            except UnicodeDecodeError:
                out.append(Finding(path=f"{rel_dir}/{name}", message=f"{prefix}skills_mode inline needs UTF-8 text"))
            except OSError:
                continue  # missing or unreadable files are reported above
    for tool in agent.tools:
        if tool not in BUILTIN_TOOL_NAMES:
            out.append(Finding(path=rel, message=f"{prefix}unknown tool: {tool}"))


def _check_profiles(
    agent: AgentDefinition,
    rel: str,
    prefix: str,
    sandboxes: dict,
    have_model_profiles: bool,
    models: dict,
    out: list[Finding],
) -> None:
    """The sandbox and model profiles the agent names exist (same severities for base and variants)."""
    sandbox_id = agent.runtime.sandbox_profile
    if sandbox_id not in sandboxes:
        needed = any(t in SANDBOXED_TOOLS for t in agent.tools)
        out.append(
            Finding(
                path=rel,
                severity="error" if needed else "warning",
                message=f"{prefix}sandbox profile not found: {sandbox_id}",
            )
        )
    profile = models.get(agent.runtime.model_profile)
    if profile is not None:
        for problem in settings_problems(profile, agent.runtime.model):
            out.append(Finding(path=rel, message=f"{prefix}{problem}"))
    if have_model_profiles and agent.runtime.model_profile not in models:
        out.append(
            Finding(
                path=rel,
                severity="warning",
                message=f"{prefix}model profile not found in model-profiles/: {agent.runtime.model_profile}",
            )
        )


def _lint_agent(
    root: Path,
    agent_dir: Path,
    mcps: dict[str, McpServerManifest],
    sandboxes: dict,
    have_model_profiles: bool,
    models: dict,
    out: list[Finding],
) -> None:
    rel_dir = f"agents/{agent_dir.name}"
    definition = agent_dir / "agent.yaml"
    if not definition.is_file():
        out.append(Finding(path=f"{rel_dir}/agent.yaml", message="missing"))
        return
    rel = f"{rel_dir}/agent.yaml"
    agent = _load(definition, AgentDefinition, rel, out)
    if agent is None:
        return
    if agent.id != agent_dir.name:
        out.append(Finding(path=rel, message=f"id {agent.id!r} does not match directory {agent_dir.name!r}"))
    _check_files_and_tools(agent, agent_dir, rel, "", out)
    manifests: list[McpServerManifest] = []
    seen: set[str] = set()
    for ref in agent.mcp_servers:
        try:
            server_id, version = parse_mcp_ref(ref)
        except ValueError as exc:
            out.append(Finding(path=rel, message=str(exc)))
            continue
        if server_id in seen:
            out.append(Finding(path=rel, message=f"MCP server listed twice: {server_id}"))
            continue
        seen.add(server_id)
        manifest = mcps.get(server_id)
        if manifest is None:
            out.append(Finding(path=rel, message=f"MCP server not found: {server_id}"))
        elif manifest.version != version:
            out.append(
                Finding(
                    path=rel, message=f"MCP server {server_id} is version {manifest.version}, agent requires {version}"
                )
            )
        else:
            manifests.append(manifest)
    if len(manifests) == len(agent.mcp_servers) and mcp_ref_problem(agent, manifests) == "network_not_permitted":
        out.append(
            Finding(
                path=rel,
                message=(
                    "an MCP server needs open network (network: open or allowlist) "
                    "but permissions.network_open is not set"
                ),
            )
        )
    elif agent.permissions.network_open and not any(m.network != "none" for m in manifests):
        out.append(
            Finding(
                path=rel,
                severity="warning",
                message="permissions.network_open is set but no referenced MCP server needs open network",
            )
        )
    _check_profiles(agent, rel, "", sandboxes, have_model_profiles, models, out)
    # Problems the variant inherits from the base agent are already reported above; only new ones count.
    inherited = {(f.path, f.message) for f in out if f.path.startswith(rel_dir)}
    for name in agent.variants:
        try:
            effective = apply_variant(agent, name)
        except VariantError as exc:
            out.append(Finding(path=rel, message=f"variants.{name}: {exc}"))
            continue
        prefix = f"variants.{name}: "
        found: list[Finding] = []
        _check_files_and_tools(effective, agent_dir, rel, prefix, found)
        _check_profiles(effective, rel, prefix, sandboxes, have_model_profiles, models, found)
        out.extend(f for f in found if (f.path, f.message.removeprefix(prefix)) not in inherited)


def lint_repo(root: Path | str, only_agent: str | None = None) -> list[Finding]:
    """All findings under `root`, ordered by path. `only_agent` limits the check to one agent directory
    (the manifests and profiles it references are still read, but their own files are not linted)."""
    root = Path(root)
    out: list[Finding] = []
    if only_agent is None:
        sandboxes = _lint_files(root, "sandbox-profiles", SandboxProfile, out)
        mcps = _lint_files(root, "mcp-servers", McpServerManifest, out)
        models = _lint_files(root, "model-profiles", ModelEndpointProfile, out)
        for model_id, mp in models.items():
            base_url = getattr(mp.endpoint, "base_url", None)
            host = (urlparse(base_url).hostname if base_url else None) or mp.endpoint.kind
            if mp.provider_pin and host != "openrouter.ai":
                out.append(
                    Finding(
                        path=f"model-profiles/{model_id}.yaml",
                        severity="warning",
                        message=f"provider_pin is only honoured by OpenRouter; {mp.id} uses {host}",
                    )
                )
        for server_id, m in mcps.items():
            if m.network == "allowlist" and any(h.strip() == "*" for h in m.allowed_hosts):
                out.append(
                    Finding(
                        path=f"mcp-servers/{server_id}.yaml",
                        severity="warning",
                        message=(
                            'allowed_hosts contains "*": the server can reach any public host, which is also a way '
                            "to send data out; list the hosts it needs"
                        ),
                    )
                )
    else:
        quiet: list[Finding] = []
        sandboxes = _lint_files(root, "sandbox-profiles", SandboxProfile, quiet)
        mcps = _lint_files(root, "mcp-servers", McpServerManifest, quiet)
        models = _lint_files(root, "model-profiles", ModelEndpointProfile, quiet)
    agents_dir = root / "agents"
    if agents_dir.is_dir():
        for agent_dir in sorted(p for p in agents_dir.iterdir() if p.is_dir() and not p.is_symlink()):
            if only_agent is None or agent_dir.name == only_agent:
                _lint_agent(root, agent_dir, mcps, sandboxes, (root / "model-profiles").is_dir(), models, out)
    if only_agent is not None and not (agents_dir / only_agent).is_dir():
        out.append(Finding(path=f"agents/{only_agent}", message="agent directory missing"))
    if only_agent is None:
        out += [Finding(path=path, message=message) for path, message in lint_project(root)]
    return sorted(out, key=lambda f: (f.path, f.severity != "error", f.message))


_LOCAL_PROFILE = "local-default"
_LOCAL_FIX = "run `maef init`"
_PROFILE_FIX = (
    "copy examples/model-profiles/openrouter.yaml to model-profiles/ (or the matching openrouter-*.yaml), "
    "or run `maef init --backend openrouter`"
)


def lint_experiments(root: Path | str, strict: bool = False) -> list[Finding]:
    """Findings for `experiments/**/*.yaml` under `root`, at each spec's repo-relative path.

    A spec whose arms cannot be pinned only because a model profile is missing is a warning (an error with
    `strict`), like the missing-profile finding for agents: model profiles are local and gitignored, so a
    clean checkout, CI or a fresh `maef init` lacks the example ones, which says nothing about whether the
    spec is well formed."""
    from .experiments import load_spec_file, project_definitions
    from .scoring import resolve_name

    root = Path(root)
    directory = root / "experiments"
    if not directory.is_dir():
        return []
    definitions = project_definitions(root)
    out: list[Finding] = []
    for path in sorted(directory.rglob("*.yaml")):
        rel = path.relative_to(root).as_posix()
        spec = None
        try:
            checked = load_spec_file(path, definitions)
            errors, spec = checked.errors, checked.spec
        except (ValueError, OSError) as exc:  # e.g. an agent.yaml the registry cannot parse
            errors = []
            out.append(Finding(path=rel, message=f"cannot check the spec: {type(exc).__name__}: {exc}"))
        for name in spec.metrics if spec is not None else []:
            if resolve_name(name) is None:
                out.append(
                    Finding(
                        path=rel,
                        message=f"metric {name} is not in the registry; it must be posted as an external score",
                        severity="warning",
                    )
                )
        for err in errors:
            missing = err.code == "missing_model_profiles" and not strict
            fix = _LOCAL_FIX if str(err).endswith(f": {_LOCAL_PROFILE}") else _PROFILE_FIX
            message = f"{err}. Fix: {fix}" if missing else str(err)
            out.append(Finding(path=rel, message=message, severity="warning" if missing else "error"))
    return out


def lint_task_suites(root: Path | str) -> list[Finding]:
    """Findings for the task suites under `tasks/` (B.1): a finding per problem, at the file it is in, with the line
    number of a bad `cases.jsonl` line in the message."""
    from .bench.suites import check_project

    root = Path(root)
    out: list[Finding] = []
    for report in check_project(root):
        for name, message in report.problems:
            path = f"tasks/{report.name}/{name}" if name else f"tasks/{report.name}"
            out.append(Finding(path=path, message=message))
        for message in report.warnings:
            out.append(Finding(path=f"tasks/{report.name}/task.yaml", message=message, severity="warning"))
    return out
