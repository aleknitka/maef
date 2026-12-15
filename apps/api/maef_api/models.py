import re
from datetime import date
from ipaddress import ip_address
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, JsonValue, computed_field, field_validator, model_validator

from . import harnesses
from .artifacts import ArtifactRef
from .endings import Ending, ending_of

PROFILE_ID_PATTERN = r"^[a-z][a-z0-9-]{1,62}$"
# Dialects the worker has an adapter for; Runs refuses to admit anything else.
SUPPORTED_DIALECTS = ("bedrock-converse", "openai-compatible", "anthropic")
# Decision models answer typed questions about a state (POST /api/v1/decisions); agents cannot use them.
DECISION_DIALECTS = ("decisions-api", "workers-ai-decision")


class BedrockEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["amazon-bedrock"]
    region: str = Field(pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")
    # Foundation model ID or inference profile ID (eu./global. prefix).
    model_id: str = Field(pattern=r"^[a-z0-9.:-]+$")
    # Where requests may be served: the selected Region only, a geography, or anywhere.
    routing: Literal["in-region", "geo", "global"]


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class _HttpEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str
    model_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:/-]+$")

    # Explicit opt-in for LAN hosts (LM Studio/Ollama on another box, or the Windows host seen from WSL2).
    allow_private_network: bool = False

    @field_validator("base_url")
    @classmethod
    def _safe_url(cls, v: str) -> str:
        u = urlparse(v)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("base_url must be http(s)://host[:port][/path] with no credentials or query")
        return v.rstrip("/")

    @model_validator(mode="after")
    def _http_only_for_local(self):
        # Plain http is only for loopback or an opted-in private network,
        # so prompts and keys never cross the internet unencrypted.
        if self.base_url.startswith("http://") and not (self.is_loopback or self.allow_private_network):
            raise ValueError("http base_url requires a loopback host or allow_private_network; use https")
        return self

    @property
    def is_loopback(self) -> bool:
        host = urlparse(self.base_url).hostname
        return host is not None and is_loopback_host(host)


class OpenAICompatibleEndpoint(_HttpEndpoint):
    """OpenAI (https://api.openai.com/v1) or any local server speaking chat/completions."""

    kind: Literal["openai-compatible"]
    # OpenAI's newer models reject max_tokens; many local servers only know max_tokens.
    token_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"  # noqa: S105  request-parameter name, not a secret
    # Sent as top-level `reasoning_effort` when set (OpenAI and OpenRouter accept it).
    reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None


class AnthropicEndpoint(_HttpEndpoint):
    kind: Literal["anthropic"]
    base_url: str = "https://api.anthropic.com"


class DemoEndpoint(BaseModel):
    """The built-in fake model of `maef demo`. It makes no network call and needs no key. The ordinary API refuses
    it (`demo` is not in SUPPORTED_DIALECTS); only `maef demo` builds the runner that accepts it."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["demo"]
    model_id: str = Field(default="maef-demo-model", pattern=r"^[A-Za-z0-9._:/-]+$", max_length=200)


class DecisionsApiEndpoint(_HttpEndpoint):
    """decisions-api.dev: POST /v1/systemone (Jev and other decision models)."""

    kind: Literal["decisions-api"]
    base_url: str = "https://decisions-api.dev"


class WorkersAiEndpoint(_HttpEndpoint):
    """Cloudflare Workers AI decision models (Clef): POST /accounts/{account_id}/ai/run/{model_id}."""

    kind: Literal["cloudflare-workers-ai"]
    base_url: str = "https://api.cloudflare.com/client/v4"
    account_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    model_id: str = Field(pattern=r"^@cf/[a-z0-9._-]+/[a-z0-9._-]+$", max_length=200)


Endpoint = Annotated[
    BedrockEndpoint
    | OpenAICompatibleEndpoint
    | AnthropicEndpoint
    | DemoEndpoint
    | DecisionsApiEndpoint
    | WorkersAiEndpoint,
    Field(discriminator="kind"),
]
_KIND_DIALECT = {
    "amazon-bedrock": "bedrock-converse",
    "openai-compatible": "openai-compatible",
    "anthropic": "anthropic",
    "demo": "demo",
    "decisions-api": "decisions-api",
    "cloudflare-workers-ai": "workers-ai-decision",
}


def _text_only() -> list[Literal["text", "image"]]:
    return ["text"]


class ModelCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_modalities: list[Literal["text", "image"]] = Field(default_factory=_text_only)
    streaming: bool = False


class Pricing(BaseModel):
    """What the endpoint charges, in US dollars per million tokens. The numbers are the operator's claim, not
    the provider's: `source` says where they came from and `as_of` when, so a stale price is visible."""

    model_config = ConfigDict(extra="forbid")
    input_usd_per_mtok: float = Field(ge=0)
    output_usd_per_mtok: float = Field(ge=0)
    # When unset, cache reads and writes are charged at the input price.
    cache_read_usd_per_mtok: float | None = Field(default=None, ge=0)
    cache_write_usd_per_mtok: float | None = Field(default=None, ge=0)
    source: str = Field(min_length=1)  # a URL or a note
    as_of: date


class ProviderPin(BaseModel):
    """Which upstream providers a router (OpenRouter) may use, sent as the request's `provider` object."""

    model_config = ConfigDict(extra="forbid")
    order: list[str] = Field(min_length=1)
    allow_fallbacks: bool = False


class ModelEndpointProfile(BaseModel):
    """Model endpoint profile (see docs/ARCHITECTURE.md). Never embeds credentials."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["maef.dev/v1alpha1"]
    id: str = Field(pattern=PROFILE_ID_PATTERN)
    version: str
    display_name: str
    vendor: str
    api_dialect: Literal[
        "bedrock-converse",
        "openai-compatible",
        "anthropic",
        "demo",
        "cli-adapter",
        "decisions-api",
        "workers-ai-decision",
    ]
    endpoint: Endpoint
    # Where credentials come from, never a secret value: aws:default-chain, env:NAME, none:local.
    credential_ref: str = Field(pattern=r"^(aws:default-chain|none:local|env:[A-Z][A-Z0-9_]{1,63})$")
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    timeout_seconds: int = Field(default=300, ge=1, le=3600)
    max_retries: int = Field(default=2, ge=0, le=10)
    # Hard cap on output tokens per model call; bounds the worst-case token use of a turn.
    max_output_tokens: int = Field(default=4096, ge=1, le=1_000_000)
    # Optional prices for cost estimates and an experiment's dollar ceiling; no pricing means "unknown".
    pricing: Pricing | None = None
    # Pin the upstream provider (OpenAI-compatible routers such as OpenRouter); None sends no `provider` object.
    provider_pin: ProviderPin | None = None

    @model_validator(mode="after")
    def _dialect_matches_endpoint(self):
        if _KIND_DIALECT[self.endpoint.kind] != self.api_dialect:
            raise ValueError(f"api_dialect {self.api_dialect} does not match endpoint kind {self.endpoint.kind}")
        return self


_PINNED_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]*@sha256:[0-9a-f]{64}$")


def is_pinned_image(image: str) -> bool:
    return _PINNED_IMAGE.fullmatch(image) is not None


class SandboxProfile(BaseModel):
    """Sandbox profile: the OCI image and resource limits a run's commands execute under.
    Never embeds credentials or mounts. Tag-only images are checked at provisioning time
    (they need MAEF_ALLOW_UNPINNED_IMAGES=1 in the worker environment)."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["maef.dev/v1alpha1"]
    id: str = Field(pattern=PROFILE_ID_PATTERN)
    image: str = Field(min_length=1, max_length=300, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
    cpus: float = Field(gt=0, le=64)
    memory_mb: int = Field(ge=16, le=262_144)
    pids_limit: int = Field(ge=8, le=65_536)
    workspace_mb: int = Field(ge=1, le=65_536)
    network: Literal["none"] = "none"
    require_rootless: bool = True
    user: str = Field(default="65534:65534", pattern=r"^[0-9]+(:[0-9]+)?$")


_ENV_NAME = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
# Names that would change how the worker's own container CLI behaves, since secrets travel to it
# through its process environment (`exec -e NAME`).
_PROTECTED_ENV = frozenset({"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "PWD", "IFS", "ENV"})
_PROTECTED_ENV_PREFIXES = ("LD_", "DYLD_", "DOCKER_", "CONTAINER", "PODMAN_", "XDG_", "DBUS_", "BASH_")


class McpServerManifest(BaseModel):
    """MCP server manifest (`mcp-servers/<id>.yaml`): a stdio server that runs in its own container.
    `env` holds non-secret values only; `secrets` maps ENV_NAME to a credential_ref that the worker
    resolves at run time (never stored or logged). Tag-only images are checked at provisioning."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["maef.dev/v1alpha1"]
    id: str = Field(pattern=PROFILE_ID_PATTERN)
    version: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
    transport: Literal["stdio"]
    image: str = Field(min_length=1, max_length=300, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
    command: list[Annotated[str, Field(min_length=1, max_length=1024)]] = Field(min_length=1, max_length=64)
    env: dict[str, Annotated[str, Field(max_length=4096)]] = Field(default_factory=dict)
    secrets: dict[str, Annotated[str, Field(pattern=r"^env:[A-Z][A-Z0-9_]{1,63}$")]] = Field(default_factory=dict)
    # none: no network. allowlist: only through an enforced egress proxy (see allowed_hosts/allowed_ports).
    # open: the runtime's default network, unfiltered; discouraged.
    network: Literal["none", "allowlist", "open"]
    # allowlist only: exact hostnames, `*.suffix` (subdomains only) or `*` (any PUBLIC host; addresses
    # are always vetted by the proxy). Ports are the destination ports the proxy will connect to.
    allowed_hosts: list[Annotated[str, Field(min_length=1, max_length=253)]] = Field(
        default_factory=list, max_length=256
    )
    allowed_ports: list[Annotated[int, Field(ge=1, le=65535)]] = Field(default_factory=lambda: [443, 80], max_length=16)
    permission: Literal["read-only", "side-effects"]
    max_tools: int = Field(default=32, ge=1, le=256)
    # Container user. Defaults to nobody. "0:0" is for images that only work as root (e.g. the
    # interpreter lives under /root); it is honoured only on a rootless runtime, where container root
    # is the unprivileged host user, and always with every capability dropped and no-new-privileges.
    user: str | None = Field(default=None, pattern=r"^\d{1,10}:\d{1,10}$")

    @model_validator(mode="after")
    def _env_names(self):
        if self.network == "allowlist":
            if not self.allowed_hosts or not self.allowed_ports:
                raise ValueError("network allowlist needs allowed_hosts and allowed_ports")
            from .egress_proxy import (
                normalize_pattern,  # local: the proxy module is standalone
            )

            if any(normalize_pattern(h) is None for h in self.allowed_hosts):
                raise ValueError("allowed_hosts has an invalid entry")
        elif self.allowed_hosts or self.allowed_ports != [443, 80]:
            raise ValueError("allowed_hosts and allowed_ports are only valid with network: allowlist")
        for name in (*self.env, *self.secrets):
            if not re.fullmatch(_ENV_NAME, name) or name in _PROTECTED_ENV or name.startswith(_PROTECTED_ENV_PREFIXES):
                raise ValueError(f"environment variable name not allowed: {name}")
        if set(self.env) & set(self.secrets):
            raise ValueError("a name cannot be in both env and secrets")
        return self


class Budget(BaseModel):
    # Total model tokens (input + output) a run may use. Integers: exact and provider-neutral.
    max_tokens: int = Field(default=100_000, ge=1, le=100_000_000)
    max_duration_seconds: int = Field(default=300, ge=1, le=86400)
    max_turns: int = Field(default=20, ge=1, le=100000)


# The request settings an agent can set (the typed fields of ModelSettings); the manifest lists every one.
MODEL_SETTING_NAMES = ("max_output_tokens", "reasoning_effort", "temperature", "top_p", "seed")
# Request keys an adapter controls: `runtime.model.extra` may never set them, on any adapter.
RESERVED_REQUEST_KEYS = frozenset(
    {
        *MODEL_SETTING_NAMES,
        "model",
        "messages",
        "system",
        "tools",
        "tool_choice",
        "stream",
        "stream_options",
        "provider",
        "max_tokens",
        "max_completion_tokens",
        "modelId",
        "inferenceConfig",
        "toolConfig",
        "additionalModelRequestFields",
    }
)


class ModelSettings(BaseModel):
    """Per-agent request settings (`runtime.model`). Only the fields that are set are sent. An agent can narrow
    or override the profile (a lower output cap, its own reasoning_effort) but never widen it. A setting the
    profile's adapter cannot send is refused at load unless it is listed in `optional`, which also lets the
    run drop a setting the provider rejects."""

    model_config = ConfigDict(extra="forbid")
    reasoning_effort: str | None = Field(default=None, min_length=1)
    temperature: float | None = Field(default=None, ge=0)
    top_p: float | None = Field(default=None, gt=0, le=1)
    seed: int | None = None
    max_output_tokens: int | None = Field(default=None, gt=0)
    # Extra request parameters, merged into the request body (Bedrock: additionalModelRequestFields).
    extra: dict[str, JsonValue] = Field(default_factory=dict)
    # Settings (typed names or `extra` keys) that may be ignored when unsupported or dropped when rejected.
    optional: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self):
        for key in self.extra:
            if key in RESERVED_REQUEST_KEYS:
                raise ValueError(f"runtime.model.extra key {key!r} collides with a request key MAEF controls")
        known = {*MODEL_SETTING_NAMES, *self.extra}
        for name in self.optional:
            if name not in known:
                raise ValueError(f"runtime.model.optional names {name!r}, which is not a setting or an extra key")
            if name == "max_output_tokens":
                raise ValueError("runtime.model.optional cannot name max_output_tokens: it is always sent")
        if len(set(self.optional)) != len(self.optional):
            raise ValueError("runtime.model.optional lists a name twice")
        return self


class ToolLimits(BaseModel):
    """Per-agent limits on the built-in tools (`runtime.tool_limits`). Each may only narrow the harness-wide
    limit (tools.DEFAULT_EXEC_TIMEOUT, tools.MAX_RESULT_BYTES); a larger value is refused at load and in lint.
    The run's own deadline still caps the exec timeout. None keeps the harness-wide limit."""

    model_config = ConfigDict(extra="forbid")
    # Seconds one run_command may take.
    exec_timeout_s: float | None = Field(default=None, gt=0)
    # Bytes of any one built-in tool result the model sees (longer results are truncated with a marker).
    max_result_bytes: int | None = Field(default=None, ge=1024)


SkillsMode = Literal["inline", "on_demand"]


class Runtime(BaseModel):
    model_profile: str = "local-default"
    sandbox_profile: str = "restricted-local"
    # on_demand: skills are listed in `skills` and read with read_agent_file. inline: the pinned skill files are
    # also rendered into the system prompt (see PinnedDefinition.system_prompt).
    skills_mode: SkillsMode = "on_demand"
    # Unset keeps the harness-wide tool limits; the manifest digest of such a run is unchanged.
    tool_limits: ToolLimits | None = None
    # Unset sends nothing beyond the profile; the manifest digest of such a run is unchanged.
    model: ModelSettings | None = None
    # The loop that runs the agent: `maef` (built in) or an entry of harnesses.REGISTRY (a container). The
    # default keeps the digest of every existing run.
    harness: str = "maef"
    # Options of that harness, checked against its options model; the built-in loop accepts none.
    harness_options: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _harness_known(self):
        if found := harnesses.problems(self.harness, self.harness_options):
            raise ValueError("; ".join(found))
        return self


class AgentPermissions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Lets MCP servers whose manifest says `network: allowlist` or `open` run. Default: no network anywhere.
    network_open: bool = False


class BudgetOverride(BaseModel):
    """A request's budget: each field may only tighten the agent's ceiling; omitted fields keep it."""

    model_config = ConfigDict(extra="forbid")
    max_tokens: int | None = Field(default=None, ge=1, le=100_000_000)
    max_duration_seconds: int | None = Field(default=None, ge=1, le=86400)
    max_turns: int | None = Field(default=None, ge=1, le=100000)


VARIANT_NAME_PATTERN = r"^[a-z][a-z0-9-]{0,62}$"
_VARIANT_NAME = re.compile(VARIANT_NAME_PATTERN)


class ListChange(BaseModel):
    """Edit a list in a variant: `add` appends names not already present, `remove` drops names."""

    model_config = ConfigDict(extra="forbid")
    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


# A list field in a variant: a plain list replaces the base list; a ListChange edits it.
ListEdit = list[str] | ListChange


class RuntimeOverlay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_profile: str | None = None
    sandbox_profile: str | None = None
    # Merged field by field over the base `runtime.model`; a field set to null unsets it.
    model: ModelSettings | None = None
    skills_mode: SkillsMode | None = None
    # Merged field by field over the base `runtime.tool_limits`; a field set to null unsets it.
    tool_limits: ToolLimits | None = None
    # Replace the base agent's harness and, as a whole, its options (an explicit `{}` clears them).
    harness: str | None = None
    harness_options: dict[str, JsonValue] | None = None


class PermissionsOverlay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    network_open: bool | None = None


class Variant(BaseModel):
    """A named overlay on an agent definition (`agent@name`). Unset fields keep the base value; maps
    (runtime, permissions, budget) merge field by field; list fields are replaced or edited with
    add/remove. The base agent is the envelope: a variant may narrow the budget, tools, MCP servers and
    network permission but never widen them; instructions, skills and profiles may change freely."""

    model_config = ConfigDict(extra="forbid")
    description: str = ""
    instructions: str | None = None
    skills: ListEdit | None = None
    tools: ListEdit | None = None
    mcp_servers: ListEdit | None = None
    # Plugin/component references: a variant may only drop or re-pin what the base agent declares (see variants.py).
    components: ListEdit | None = None
    permissions: PermissionsOverlay | None = None
    runtime: RuntimeOverlay | None = None
    budget: BudgetOverride | None = None


class AgentDefinition(BaseModel):
    schema_version: Literal["maef.dev/v1alpha1"]
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,62}$")
    version: str
    display_name: str
    description: str
    capabilities: list[str] = Field(default_factory=list)
    instructions: str = "SYSTEM.md"
    skills: list[str] = Field(default_factory=list)
    # Built-in tool names (see tools.BUILTIN_TOOL_NAMES), validated when the definition is pinned.
    tools: list[str] = Field(default_factory=list)
    # "<id>@<version>" references to mcp-servers/<id>.yaml; the version must match exactly.
    mcp_servers: list[str] = Field(default_factory=list)
    permissions: AgentPermissions = Field(default_factory=AgentPermissions)
    runtime: Runtime = Field(default_factory=Runtime)
    budget: Budget = Field(default_factory=Budget)
    outputs: list[str] = Field(default_factory=list)
    # Named overlays selected with `<id>@<name>`; each pins to its own digest. See Variant.
    variants: dict[str, Variant] = Field(default_factory=dict)
    # Components (A.1): `kind/name@1.2.3`, `kind/name@^1.2.3`, `kind/name@~1.2.3`, `kind/name@sha256:<hex>`, or a
    # project-relative path to a component folder. Omitted when empty, so existing definitions are unchanged.
    components: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)

    @field_validator("variants")
    @classmethod
    def _variant_names(cls, v: dict[str, Variant]) -> dict[str, Variant]:
        for name in v:
            if not _VARIANT_NAME.fullmatch(name):
                raise ValueError(f"variant name must match {VARIANT_NAME_PATTERN}: {name!r}")
        return v

    @model_validator(mode="after")
    def _harness_mcp(self):
        entry = harnesses.get(self.runtime.harness)
        if entry is not None and self.mcp_servers and not entry.supports_mcp:
            raise ValueError(f"runtime.harness {self.runtime.harness} cannot use mcp_servers yet")
        return self


class SlotKey(BaseModel):
    """One planned slot of an experiment: (arm, seed, noise, repeat). Attempts are the ledger's business."""

    model_config = ConfigDict(extra="forbid")
    experiment_id: str = Field(min_length=1)
    arm: str = Field(min_length=1)
    seed: int
    noise: int
    repeat: int = Field(ge=1)


class RunExperiment(BaseModel):
    """The experiment slot a run fills."""

    id: str
    arm: str
    seed: int
    noise: int
    repeat: int
    attempt: int


class RunRequest(BaseModel):
    agent_id: str
    instruction: str = Field(min_length=1, max_length=20000)
    budget: BudgetOverride | None = None
    # Run the definition as committed at this revision: a 40-hex commit sha, or a branch/tag name that is
    # resolved to a sha when the run is submitted. Omitted: the working tree (dirty state applies).
    agent_revision: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
    # Fill this experiment slot with the run (the arm's agent must match); None for an ordinary run.
    experiment: SlotKey | None = None
    # An inline overlay applied after the named variant, validated and applied like a variant (it never widens
    # the agent). It is what an experiment arm's `overrides` become; its bytes are part of the definition digest.
    overrides: Variant | None = None
    # Dev mode (A.2): admit an agent that declares components without a matching maef.lock; the manifest records it.
    no_lock: bool = False


class RunPreview(BaseModel):
    agent_id: str
    variant: str | None = None
    instruction: str
    effective_budget: Budget
    model_profile: str
    sandbox_profile: str
    skills: list[str]
    mcp_servers: list[str]
    # The tokens admission would reserve for this run (the same computation `Runs.submit` uses).
    reserved_tokens: int
    status: Literal["preview_only"] = "preview_only"
    message: str = "No model invocation or sandbox execution has occurred."


class ExecutionEvent(BaseModel):
    run_id: str
    seq: int
    type: str
    ts: str
    payload: dict = Field(default_factory=dict)


class ServedModel(BaseModel):
    """What the provider reported about who served one model call. A field is None when the provider did not
    report it; nothing is inferred (the requested model id is never copied here)."""

    model_config = ConfigDict(extra="forbid")

    model_id: str | None = None
    provider: str | None = None
    system_fingerprint: str | None = None
    route: str | None = None

    def reported(self) -> dict[str, str]:
        return {k: v for k, v in self.model_dump().items() if v is not None}


class RunRecord(BaseModel):
    id: str
    kind: Literal["agent", "decision"] = "agent"
    status: Literal["admitted", "leased", "running", "succeeded", "failed", "cancelled"]
    agent_id: str
    git_rev: str | None
    dirty: bool
    definition_digest: str
    profile_digest: str
    effective_budget: Budget
    reserved_tokens: int
    tokens_used: int | None
    terminal_reason: str | None
    created_at: str
    finished_at: str | None
    cancel_requested: bool = False
    # sha256 of the run's conditions (manifest.py); None until the worker records the manifest.
    manifest_digest: str | None = None
    # The variant the run targeted (`agent@variant`); None for the base agent. agent_id stays the base id.
    variant: str | None = None
    # The experiment slot the run fills; None for an ordinary run.
    experiment: RunExperiment | None = None
    # Served-model consistency over the run's model.response events (see served.py): True when every turn that
    # reported agrees, False when they disagree, None when no turn reported anything (or the run is not settled).
    served_consistent: bool | None = None
    # The distinct served (model_id, provider, system_fingerprint) tuples with the number of turns each.
    served_values: list[dict] | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ending(self) -> Ending | None:
        """`agent` (the agent's own outcome), `infrastructure` (a loss) or `configuration` (a deterministic rejection,
        never retried); None until the run ends."""
        return ending_of(self.terminal_reason)


class RunDetail(RunRecord):
    events: list[ExecutionEvent]


EXPERIMENT_STATUSES = ("planned", "running", "stopped", "finished")
SLOT_STATES = ("planned", "submitted", "abandoned")


class ExperimentRecord(BaseModel):
    """A stored experiment without its spec bytes (`Ledger.experiment_spec`). `counts` are per slot, by its
    latest attempt: planned/submitted/abandoned, and for slots in state `submitted` (whose latest attempt has a
    run): succeeded, failed, cancelled, infrastructure_loss (an infrastructure ending, whatever the status) and
    in_flight. An abandoned slot whose run finished counts only as abandoned."""

    id: str
    spec_id: str
    question: str
    spec_digest: str
    git_rev: str | None
    created_by: str
    created_at: str
    status: Literal["planned", "running", "stopped", "finished"]
    stop_reason: str | None
    shuffle_seed: int
    ceiling_usd: float | None
    arms: dict
    counts: dict[str, int]


class ExperimentListItem(ExperimentRecord):
    """An experiment as the index lists it: the record plus its size and the headline of its stored report.
    `headline` is None when no report is stored (a list never computes one): {metric, arm, baseline, diff,
    verdict} of the first comparison, the one for the filtered metric when given."""

    arm_count: int
    run_count: int
    headline: dict | None = None


class ExperimentSlot(BaseModel):
    arm: str
    seed: int
    noise: int
    repeat: int
    attempt: int
    split: str | None
    state: Literal["planned", "submitted", "abandoned"]
    run_id: str | None
    run_status: str | None
    ending: Ending | None


class ExperimentCreate(BaseModel):
    """POST /experiments: the spec file's text. The server validates it against its own definitions."""

    model_config = ConfigDict(extra="forbid")
    spec_yaml: str = Field(min_length=1, max_length=1_000_000)
    git_rev: str | None = Field(default=None, max_length=200)
    shuffle_seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    # Acknowledges a plan that includes test-split seeds (maef#450); both are needed, or the create is refused 409.
    use_test_split: bool = False
    test_split_why: str | None = Field(default=None, max_length=500)
    # Dev mode (A.2): do not require maef.lock for arms that declare components.
    no_lock: bool = False


class ExperimentStatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["planned", "running", "stopped", "finished"]
    reason: str | None = Field(default=None, max_length=500)


class ExperimentStopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=500)


class CeilingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ceiling_usd: float | None = Field(default=None, gt=0)


class ScoresBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1)
    scores: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")], float] = Field(min_length=1)
    source: str = Field(min_length=1, max_length=100)


class ExperimentSpend(BaseModel):
    """What the experiment's runs cost (priced with the arms' model profiles) and what may still be charged."""

    spent_usd: float
    reserved_usd: float | None  # unsettled runs' reservations at the dearer price; None when an arm is unpriced
    ceiling_usd: float | None
    reserved_tokens_in_flight: int = 0
    reserved_by_arm: dict[str, int] = Field(default_factory=dict)
    tokens_by_arm: dict[str, dict[str, int]] = Field(default_factory=dict)
    reported_runs: int = 0
    judge_usd: float = 0.0  # the model judge's cost, already included in spent_usd


class ArmProgress(BaseModel):
    done: int = 0
    in_flight: int = 0
    queued: int = 0
    lost: int = 0  # latest attempt ended as an infrastructure loss and no retry is recorded yet
    abandoned: int = 0


class ExperimentProgress(BaseModel):
    by_arm: dict[str, ArmProgress]
    total: int
    done: int  # slots whose latest attempt has an agent ending (abandoned slots are counted apart)


class ExperimentDetail(ExperimentRecord):
    slots: list[ExperimentSlot]
    spend: ExperimentSpend
    progress: ExperimentProgress
    eta_seconds: float | None
    # Acknowledged test-split uses recorded for this experiment's agent(s) and task family (maef#450).
    test_split_uses: int = 0
    test_split_unacknowledged: int = 0


class ResultManifest(BaseModel):
    """Written as the final run event. Usage is in tokens as reported by the provider."""

    run_id: str
    status: Literal["succeeded", "failed", "cancelled"]
    agent_id: str
    agent_revision: str | None
    dirty: bool
    definition_digest: str
    model_profile_revision: str
    input_tokens: int = 0
    output_tokens: int = 0
    tokens_used: int
    terminal_reason: str
    artifacts: list[ArtifactRef] = Field(default_factory=list)
