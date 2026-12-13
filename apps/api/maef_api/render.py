"""`maef agent render`: what the first model call of a run would contain, without running anything.

The request body comes from the same pieces a run uses: `harness.first_turn` (system prompt and first user
message), the built-in tool specs, and the adapter's own `build_request`. Nothing here calls a model, reads a
credential or starts an MCP server.
"""

import difflib
import json
from dataclasses import dataclass, field

from .adapters.anthropic import AnthropicAdapter
from .adapters.base import ToolSpec
from .adapters.bedrock import BedrockAdapter
from .adapters.openai_compatible import OpenAICompatibleAdapter
from .credentials import Credentials
from .definitions import Definitions, PinnedDefinition, ResolveError
from .harness import first_turn, output_cap
from .manifest import build_conditions, digest_conditions
from .model_settings import resolve, settings_problems
from .models import Variant
from .tools import builtin_specs, effective_tool_limits

DEFAULT_TASK = "<task instruction>"


class RenderError(Exception):
    """The agent cannot be rendered (unknown agent, variant or profile; no request builder for the profile)."""


@dataclass(frozen=True)
class Rendered:
    ref: str
    task: str
    pinned: PinnedDefinition
    system: str
    first_message: str
    tools: list[ToolSpec]
    request: dict
    manifest_digest: str | None
    notes: list[str] = field(default_factory=list)


def _adapter(profile):
    try:
        if profile.api_dialect == "openai-compatible":
            return OpenAICompatibleAdapter(profile, Credentials({}))  # empty environment: never reads a secret
        if profile.api_dialect == "anthropic":
            return AnthropicAdapter(profile, Credentials({}))
        if profile.api_dialect == "bedrock-converse":
            return BedrockAdapter(profile)
    except (TypeError, ValueError) as exc:
        raise RenderError(f"profile {profile.id} cannot be rendered: {exc}") from None
    raise RenderError(f"profile {profile.id} (api_dialect {profile.api_dialect}) has no chat request builder")


def render_agent(
    definitions: Definitions,
    ref: str,
    task: str = DEFAULT_TASK,
    profile_id: str | None = None,
    overrides: Variant | None = None,
) -> Rendered:
    """`overrides` is an inline overlay applied after the variant: what an experiment arm's run resolves to."""
    try:
        pinned = definitions.resolve(ref, overrides=overrides)
        if profile_id is not None:
            profile, _, digest = definitions.resolve_profile(profile_id)
            if problems := settings_problems(profile, pinned.agent.runtime.model):
                raise RenderError(f"profile {profile_id}: {'; '.join(problems)}")
            pinned = pinned.model_copy(update={"profile": profile, "profile_digest": digest})
    except ResolveError as exc:
        raise RenderError(str(exc)) from None
    agent = pinned.agent
    system, messages = first_turn(pinned, task)
    tools = builtin_specs(agent.tools)
    request = _adapter(pinned.profile).build_request(
        system=system,
        messages=messages,
        tools=tools,
        max_output_tokens=output_cap(pinned),
        settings=agent.runtime.model,
        dropped=frozenset(),
    )
    notes = []
    digest = None
    if pinned.mcp_servers:
        names = ", ".join(m.id for m in pinned.mcp_servers)
        notes.append(
            f"MCP servers not started, so their tools are NOT in the request or the manifest digest: {names}. "
            "Their tool lists are only known at run time."
        )
    else:
        digest = digest_conditions(build_conditions(pinned, agent.budget, task, tools))[0]
    return Rendered(ref, task, pinned, system, messages[0].text, tools, request, digest, notes)


def canonical(value) -> str:
    """Deterministic JSON: sorted keys, two-space indent."""
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False)


def render_json(r: Rendered) -> str:
    return canonical(r.request)


def _section(title: str, body: str) -> str:
    return f"== {title} ==\n{body}\n"


def render_text(r: Rendered) -> str:
    pinned = r.pinned
    agent, profile = pinned.agent, pinned.profile
    settings = "\n".join(
        f"{n}: {s.status}"
        + (f" value={json.dumps(s.value)}" if s.status != "unset" else "")
        + (f" wire={s.wire_name}" if s.wire_name else "")
        for n, s in resolve(profile, agent.runtime.model).items()
    )
    timeout, size = effective_tool_limits(agent.runtime.tool_limits)
    limits = (
        f"exec_timeout_seconds: {timeout:g}\nmax_tool_result_bytes: {size}\nskills_mode: {agent.runtime.skills_mode}"
    )
    endpoint = (
        f"profile: {profile.id}\nendpoint kind: {profile.endpoint.kind}\nmodel_id: {profile.endpoint.model_id}"
        f"\nmax_output_tokens (cap sent): {output_cap(pinned)}"
    )
    manifest = (
        f"definition digest: {pinned.definition_digest}\n"
        f"manifest digest (would-be): {r.manifest_digest or 'not computed (MCP tools unknown)'}\n"
        "assumes: this task text; the agent's own budget; the tool specs shown above (built-ins only); no sandbox "
        "container info; this host's environment and harness version.\n"
        "run time only: run id and time (not in the digest), a --max-* budget override, the sandbox runtime's info, "
        "MCP tool lists, a different host or harness build. Any of these makes the real digest differ."
    )
    parts = [
        f"agent: {r.ref}\ntask: {r.task}\n",
        _section("system prompt", r.system),
        _section("first user message", r.first_message),
        _section(
            "tool definitions",
            canonical([{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in r.tools])
            if r.tools
            else "(none)",
        ),
        _section("model settings", settings),
        _section("tool limits", limits),
        _section("model profile", endpoint),
        _section("digests", manifest),
    ]
    if r.notes:
        parts.append(_section("notes", "\n".join(r.notes)))
    return "\n".join(parts)


def unified_diff(a: str, b: str, name_a: str, name_b: str) -> str:
    return "\n".join(difflib.unified_diff(a.splitlines(), b.splitlines(), name_a, name_b, lineterm=""))
