"""Run manifest: every condition that could change a run, written down before the first model call.

Two runs whose manifests have the same `digest` were given the same inputs: the same agent files,
prompt, tool definitions, request settings, model endpoint, sandbox, MCP servers, harness and host
software. Any difference between them is then model randomness, not an unrecorded setting.

The manifest is stored as the `run-manifest.json` artifact and announced by a `manifest.recorded`
event; the ledger copies its digest onto the run record (`manifest_digest`).

`digest` is sha256 over the canonical JSON of `conditions` only. Values that differ between otherwise
identical runs (run id, time, host name) live in `context`, which is stored but never digested.
`sections` holds one digest per top-level part of `conditions`, so two runs can be compared part by
part ("these arms differ only in `settings`").

Canonical JSON: keys sorted, no whitespace, UTF-8, no ASCII escaping. A field that is unknown is
recorded as null, never guessed.
"""

import functools
import hashlib
import json
import platform
import socket
import subprocess
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from . import harnesses
from .adapters.base import ToolSpec
from .definitions import PinnedDefinition
from .model_settings import resolve
from .models import MODEL_SETTING_NAMES, Budget, is_pinned_image
from .tools import effective_tool_limits

MANIFEST_VERSION = "1"
ARTIFACT_NAME = "run-manifest.json"
EVENT_TYPE = "manifest.recorded"
DISTRIBUTION = "maef-control-plane"

# Request settings MAEF knows about. Every one is listed in every manifest, sent or not, so an absent
# setting is visibly `unset` rather than silently missing.
SETTING_NAMES = MODEL_SETTING_NAMES


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RequestSetting(_Strict):
    # `ignored`: set by the agent but unsupported by the adapter (optional). `rejected` appears in the run.settings
    # event only (see request_settings); the manifest is written before the run.
    status: Literal["sent", "unset", "ignored", "rejected"]
    value: JsonValue = None
    # The parameter name on the wire, e.g. `max_completion_tokens` or `inferenceConfig.maxTokens`.
    wire_name: str | None = None


class ComponentConditions(_Strict):
    """A component the agent uses (A.1): its identity is `digest`; `source` is the reference as written in agent.yaml
    and `path` the project-relative folder it was read from (a local component)."""

    kind: str
    name: str
    version: str
    digest: str
    source: str
    path: str | None = Field(default=None, exclude_if=lambda v: v is None)
    # What a plugin contributes (2.9): `skill:<path>`, `mcp:<id>@<version>`, `prompt:<path>`, `hooks`.
    # Omitted when empty, so every other component record keeps its digest.
    contributes: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)


class AgentConditions(_Strict):
    id: str
    version: str
    git_rev: str | None
    dirty: bool
    definition_digest: str
    # The variant applied to the base agent (`agent@variant`); None for the base agent.
    variant: str | None = None
    # sha256 of every pinned file by agent-relative path, agent.yaml and MCP manifests included; an inline
    # overlay (an experiment arm's `overrides`) is `overrides.json`, its canonical JSON.
    files: dict[str, str]
    skills: list[str]
    tools: list[str]
    mcp_servers: list[str]
    budget: Budget
    # Added in A.1. Omitted when the agent lists no components, so manifests stored before it keep their digest.
    components: list[ComponentConditions] = Field(default_factory=list, exclude_if=lambda v: not v)
    # Added in A.2. True when an agent with components ran without a matching maef.lock (dev --no-lock); omitted
    # otherwise.
    unlocked: bool = Field(default=False, exclude_if=lambda v: not v)


class ModelConditions(_Strict):
    profile_id: str
    profile_version: str
    profile_digest: str
    api_dialect: str
    vendor: str
    # The endpoint as requested (kind, base URL or region, model id, routing). Never a credential.
    endpoint: dict
    credential_ref: str
    timeout_seconds: int
    max_retries: int
    # The provider pin ({order, allow_fallbacks}); None when the profile sets none.
    # Added in 2.3. Omitted when unset (absent means no pin), so manifests stored before it keep their digest.
    provider_pin: dict | None = Field(default=None, exclude_if=lambda v: v is None)


class PromptConditions(_Strict):
    system: str
    first_message: str


class ToolDefinition(_Strict):
    name: str
    description: str
    input_schema: dict
    # The MCP server that provides the tool; None for built-in tools.
    server: str | None = None


class SandboxConditions(_Strict):
    profile_id: str
    profile_digest: str | None
    image: str
    # The sha256 the image reference pins; None when the profile names a tag only.
    image_digest: str | None
    image_pinned: bool
    cpus: float
    memory_mb: int
    pids_limit: int
    workspace_mb: int
    network: str
    user: str
    require_rootless: bool


class McpConditions(_Strict):
    id: str
    version: str
    manifest_digest: str
    image: str
    image_pinned: bool
    network: str
    allowed_hosts: list[str]
    allowed_ports: list[int]
    permission: str
    max_tools: int


class HarnessConditions(_Strict):
    name: str = "maef"
    version: str
    # The git commit of the MAEF source the worker runs; None for an installed wheel.
    source_commit: str | None
    source_dirty: bool | None
    # Recorded always (on_demand, the harness-wide limits unless the agent narrows them), so digests of runs that
    # use the defaults are the digests they always had.
    skills_mode: Literal["inline", "on_demand"] = "on_demand"
    exec_timeout_seconds: float
    max_tool_result_bytes: int
    # An external harness (H.2). Omitted for the built-in loop, so the digest of a maef run is what it always was.
    # `image_digest` is None for an image referenced by tag only; `options` is the agent's runtime.harness_options.
    image: str | None = Field(default=None, exclude_if=lambda v: v is None)
    image_digest: str | None = Field(default=None, exclude_if=lambda v: v is None)
    # Plugin hooks that were not run: only the Claude Code harness runs them. Omitted when empty, so a
    # manifest without hook-bearing plugins keeps the digest it always had.
    hooks_not_run: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    image_pinned: bool | None = Field(default=None, exclude_if=lambda v: v is None)
    framework: str | None = Field(default=None, exclude_if=lambda v: v is None)
    framework_version: str | None = Field(default=None, exclude_if=lambda v: v is None)
    options: dict[str, JsonValue] | None = Field(default=None, exclude_if=lambda v: v is None)


class RuntimeConditions(_Strict):
    """The container runtime that runs sandboxes and MCP servers; None fields when no runtime was used."""

    runtime: str | None = None
    version: str | None = None
    rootless: bool | None = None


class EnvironmentConditions(_Strict):
    os: str
    os_release: str
    machine: str
    python_implementation: str
    python_version: str
    container: RuntimeConditions


class JudgeConditions(_Strict):
    """The judge model and rubric a suite with a `judge` grader grades with (B.4)."""

    profile_id: str
    profile_digest: str | None
    rubric_digest: str
    repeats: int


class TaskConditions(_Strict):
    """The task suite from files (B.1) an experiment run's task came from, pinned by content digest. For a suite
    graded by code or a judge (B.4) the grader files are part of `digest`; a judge adds `judge`."""

    suite: str
    digest: str
    cases: int
    cases_per_run: int
    judge: JudgeConditions | None = Field(default=None, exclude_if=lambda v: v is None)
    grader_image: str | None = Field(default=None, exclude_if=lambda v: v is None)


class Conditions(_Strict):
    agent: AgentConditions
    model: ModelConditions
    settings: dict[str, RequestSetting]
    prompt: PromptConditions
    tools: list[ToolDefinition]
    sandbox: SandboxConditions | None
    mcp_servers: list[McpConditions]
    harness: HarnessConditions
    environment: EnvironmentConditions
    # Added in B.1. Omitted for a run that is not an experiment run on a task suite from files, so other manifests
    # keep their digest.
    task: TaskConditions | None = Field(default=None, exclude_if=lambda v: v is None)


class ManifestContext(_Strict):
    """Stored with the manifest but not digested: it differs between otherwise identical runs."""

    run_id: str
    recorded_at: str
    hostname: str
    record_transcript: bool


class RunManifest(_Strict):
    manifest_version: Literal["1"] = MANIFEST_VERSION
    # sha256 hex of canonical_json(conditions).
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    # sha256 hex of canonical_json(conditions.<part>) for each top-level part.
    sections: dict[str, str]
    conditions: Conditions
    context: ManifestContext


def canonical_json(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_conditions(conditions: Conditions) -> tuple[str, dict[str, str]]:
    """(digest, per-section digests) of `conditions`, recomputable by anyone from the stored JSON."""
    data = conditions.model_dump(mode="json")
    return _sha256(canonical_json(data)), {k: _sha256(canonical_json(v)) for k, v in sorted(data.items())}


def verify(manifest: dict) -> bool:
    """True when a stored manifest's `digest` and `sections` match its `conditions`."""
    try:
        parsed = RunManifest.model_validate(manifest)
    except ValueError:
        return False
    digest, sections = digest_conditions(parsed.conditions)
    return digest == parsed.digest and sections == parsed.sections


def request_settings(pinned: PinnedDefinition) -> dict[str, RequestSetting]:
    """What the adapter for this profile puts in every request, mirroring adapters/*.py (both go through
    model_settings.resolve, so they cannot drift). Every setting is listed: `sent` with its value and wire
    name, `unset`, or `ignored` (the agent set it, the adapter cannot send it and it is optional).
    `rejected` is never here: the manifest is written before the first call and a provider rejection happens
    during the run, so the final per-setting status is the `run.settings` event instead."""
    resolved = resolve(pinned.profile, pinned.agent.runtime.model)
    return {n: RequestSetting(status=r.status, value=r.value, wire_name=r.wire_name) for n, r in resolved.items()}


def _image_digest(image: str) -> str | None:
    return image.rsplit("@sha256:", 1)[1] if is_pinned_image(image) else None


def _external_harness(name: str, options: dict) -> dict:
    """The HarnessConditions fields for an external harness; none for the built-in loop (its manifests, and so
    their digests, are unchanged)."""
    entry = harnesses.get(name)
    if entry is None or entry.image is None:
        return {}
    return {
        "name": name,
        "image": entry.image,
        "image_digest": _image_digest(entry.image),
        "image_pinned": is_pinned_image(entry.image),
        "framework": entry.framework,
        "framework_version": entry.framework_version,
        "options": dict(options),
    }


def _git(source: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(  # noqa: S603  argv list, no shell
            ["git", "-C", str(source), *args],  # noqa: S607  fixed 'git' executable resolved from PATH
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip()


@functools.cache
def harness_source() -> tuple[str, str | None, bool | None]:
    """(version, source commit, source dirty) of the running MAEF code; computed once per process.
    The commit is only known when MAEF runs from a git checkout of its own source."""
    try:
        version = metadata.version(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        version = "unknown"
    source = Path(__file__).resolve().parent
    commit = _git(source, "rev-parse", "HEAD")
    if commit is None:
        return version, None, None
    status = _git(source, "status", "--porcelain", "--", ".")
    return version, commit, (status is None or status != "")


def environment(container: dict | None = None) -> EnvironmentConditions:
    c = container or {}
    return EnvironmentConditions(
        os=platform.system(),
        os_release=platform.release(),
        machine=platform.machine(),
        python_implementation=platform.python_implementation(),
        python_version=platform.python_version(),
        container=RuntimeConditions(runtime=c.get("runtime"), version=c.get("version"), rootless=c.get("rootless")),
    )


def _task(pinned: PinnedDefinition) -> TaskConditions | None:
    pin = pinned.task_suite
    if pin is None:
        return None
    judge = JudgeConditions(**pin.judge.model_dump()) if pin.judge else None
    return TaskConditions(
        suite=pin.id,
        digest=pin.digest,
        cases=pin.cases,
        cases_per_run=pin.cases_per_run,
        judge=judge,
        grader_image=pin.grader_image,
    )


def build_conditions(
    pinned: PinnedDefinition,
    budget: Budget,
    instruction: str,
    tools: list[ToolSpec],
    *,
    tool_servers: dict[str, str] | None = None,
    container: dict | None = None,
    harness: tuple[str, str | None, bool | None] | None = None,
    env: EnvironmentConditions | None = None,
) -> Conditions:
    """Everything that could change this run. `tools` are the exact definitions sent to the model;
    `container` is the sandbox runtime's info() when one is used; `harness` and `env` default to the
    running process (tests pass them to stay independent of the host)."""
    servers = tool_servers or {}
    agent = pinned.agent
    files = {"agent.yaml": _sha256(pinned.definition_bytes)}
    files.update({name: _sha256(data) for name, data in pinned.files.items()})
    files.update({f"mcp-servers/{sid}.yaml": _sha256(data) for sid, data in sorted(pinned.mcp_bytes.items())})
    if pinned.overrides_bytes:  # only a run with an inline overlay: other runs keep their manifest digest
        files["overrides.json"] = _sha256(pinned.overrides_bytes)
    profile = pinned.profile
    sandbox = None
    if pinned.sandbox is not None:
        s = pinned.sandbox
        sandbox = SandboxConditions(
            profile_id=s.id,
            profile_digest=pinned.sandbox_digest,
            image=s.image,
            image_digest=_image_digest(s.image),
            image_pinned=is_pinned_image(s.image),
            cpus=s.cpus,
            memory_mb=s.memory_mb,
            pids_limit=s.pids_limit,
            workspace_mb=s.workspace_mb,
            network=s.network,
            user=s.user,
            require_rootless=s.require_rootless,
        )
    version, commit, dirty = harness if harness is not None else harness_source()
    used_container = container if (pinned.sandbox is not None or pinned.mcp_servers) else None
    limits = effective_tool_limits(agent.runtime.tool_limits)
    return Conditions(
        agent=AgentConditions(
            id=agent.id,
            version=agent.version,
            git_rev=pinned.git_rev,
            dirty=pinned.dirty,
            definition_digest=pinned.definition_digest,
            variant=pinned.variant,
            files=files,
            skills=list(agent.skills),
            tools=list(agent.tools),
            mcp_servers=list(agent.mcp_servers),
            budget=budget,
            components=[
                ComponentConditions(**c.model_dump(mode="json", exclude={"provides"})) for c in pinned.components
            ],
            unlocked=pinned.unlocked,
        ),
        model=ModelConditions(
            profile_id=profile.id,
            profile_version=profile.version,
            profile_digest=pinned.profile_digest,
            api_dialect=profile.api_dialect,
            vendor=profile.vendor,
            endpoint=profile.endpoint.model_dump(mode="json"),
            credential_ref=profile.credential_ref,
            timeout_seconds=profile.timeout_seconds,
            max_retries=profile.max_retries,
            provider_pin=profile.provider_pin.model_dump(mode="json") if profile.provider_pin else None,
        ),
        settings=request_settings(pinned),
        prompt=PromptConditions(system=pinned.system_prompt(), first_message=instruction),
        tools=[
            ToolDefinition(
                name=t.name, description=t.description, input_schema=t.input_schema, server=servers.get(t.name)
            )
            for t in tools
        ],
        sandbox=sandbox,
        mcp_servers=[
            McpConditions(
                id=m.id,
                version=m.version,
                manifest_digest=_sha256(pinned.mcp_bytes.get(m.id, b"")),
                image=m.image,
                image_pinned=is_pinned_image(m.image),
                network=m.network,
                allowed_hosts=list(m.allowed_hosts),
                allowed_ports=list(m.allowed_ports),
                permission=m.permission,
                max_tools=m.max_tools,
            )
            for m in pinned.mcp_servers
        ],
        harness=HarnessConditions(
            version=version,
            source_commit=commit,
            source_dirty=dirty,
            skills_mode=agent.runtime.skills_mode,
            exec_timeout_seconds=limits[0],
            max_tool_result_bytes=limits[1],
            hooks_not_run=(
                [r.name for r in pinned.components if r.kind == "plugin" and "hooks" in r.contributes]
                if agent.runtime.harness != "claude-code"
                else []
            ),
            **_external_harness(agent.runtime.harness, agent.runtime.harness_options),
        ),
        environment=env if env is not None else environment(used_container),
        task=_task(pinned),
    )


def build_manifest(conditions: Conditions, *, run_id: str, record_transcript: bool = False) -> RunManifest:
    digest, sections = digest_conditions(conditions)
    return RunManifest(
        digest=digest,
        sections=sections,
        conditions=conditions,
        context=ManifestContext(
            run_id=run_id,
            recorded_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
            hostname=socket.gethostname(),
            record_transcript=record_transcript,
        ),
    )


def manifest_bytes(manifest: RunManifest) -> bytes:
    """The stored artifact: canonical JSON, so the same manifest is always the same bytes."""
    return canonical_json(manifest.model_dump(mode="json"))
