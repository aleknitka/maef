"""Per-agent request settings (`runtime.model`): what each adapter sends, what it cannot, and run-time rejection.

One place decides the wire name and status of every setting, so the adapters, the run manifest and the
harness cannot drift apart. `resolve` answers for one profile + settings:

- `sent`: the adapter puts it in the request under `wire_name`;
- `unset`: nothing sets it (the profile's own output cap and reasoning_effort count as set);
- `ignored`: the agent set it, the adapter cannot send it, and the agent listed it in `optional`;
- `rejected`: the provider refused it during the run and it was dropped (only known at run time).

An unsupported setting that is not optional is never sent and never dropped silently: `settings_problems`
reports it and the definition is refused at load and lint.
"""

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue

from .models import (
    MODEL_SETTING_NAMES,
    AnthropicEndpoint,
    BedrockEndpoint,
    ModelEndpointProfile,
    ModelSettings,
    OpenAICompatibleEndpoint,
)

Status = Literal["sent", "unset", "ignored", "rejected"]

# What each adapter can send. An endpoint kind absent here has no chat adapter: it can send nothing.
_SUPPORTED: dict[str, frozenset[str]] = {
    "openai-compatible": frozenset(MODEL_SETTING_NAMES),
    # The Anthropic adapter does not request extended thinking, so reasoning_effort has no wire form.
    "anthropic": frozenset({"max_output_tokens", "temperature", "top_p"}),
    "amazon-bedrock": frozenset({"max_output_tokens", "temperature", "top_p"}),
}
_ANTHROPIC_WIRE = {"max_output_tokens": "max_tokens", "temperature": "temperature", "top_p": "top_p"}
_BEDROCK_WIRE = {
    "max_output_tokens": "inferenceConfig.maxTokens",
    "temperature": "inferenceConfig.temperature",
    "top_p": "inferenceConfig.topP",
}
BEDROCK_EXTRA = "additionalModelRequestFields"


@dataclass(frozen=True)
class Resolved:
    name: str
    status: Status
    value: JsonValue = None
    wire_name: str | None = None
    # Set by the agent's `runtime.model` (as opposed to the profile): only these can be rejected or dropped.
    from_agent: bool = False


def _wire(profile: ModelEndpointProfile, name: str, *, extra: bool = False) -> str | None:
    endpoint = profile.endpoint
    if isinstance(endpoint, OpenAICompatibleEndpoint):
        return endpoint.token_param if name == "max_output_tokens" else name
    if isinstance(endpoint, AnthropicEndpoint):
        return name if extra else _ANTHROPIC_WIRE.get(name)
    if isinstance(endpoint, BedrockEndpoint):
        return f"{BEDROCK_EXTRA}.{name}" if extra else _BEDROCK_WIRE.get(name)
    return None


def settings_problems(profile: ModelEndpointProfile, settings: ModelSettings | None) -> list[str]:
    """Why these settings cannot be used with this profile (empty when they can)."""
    if settings is None:
        return []
    out = []
    cap = profile.max_output_tokens
    if settings.max_output_tokens is not None and settings.max_output_tokens > cap:
        out.append(
            f"runtime.model.max_output_tokens {settings.max_output_tokens} exceeds the profile {profile.id} cap {cap}; "
            "settings can only narrow"
        )
    supported = _SUPPORTED.get(profile.endpoint.kind, frozenset())
    optional = set(settings.optional)
    for name in MODEL_SETTING_NAMES:
        if getattr(settings, name) is not None and name not in supported and name not in optional:
            out.append(
                f"{name} is not supported by the {profile.endpoint.kind} adapter; "
                "remove it or list it in runtime.model.optional to ignore it"
            )
    if settings.extra and profile.endpoint.kind not in _SUPPORTED:
        for key in settings.extra:
            if key not in optional:
                out.append(
                    f"extra key {key!r} is not supported by the {profile.endpoint.kind} adapter; "
                    "remove it or list it in runtime.model.optional to ignore it"
                )
    return out


def resolve(
    profile: ModelEndpointProfile, settings: ModelSettings | None = None, dropped: frozenset[str] = frozenset()
) -> dict[str, Resolved]:
    """Status, value and wire name of every setting (typed names first, then the `extra` keys).
    `dropped` names settings the provider rejected during the run. Raises ValueError for settings the
    profile cannot take (see settings_problems): callers validate at load, so this is a backstop."""
    problems = settings_problems(profile, settings)
    if problems:
        raise ValueError(problems[0])
    endpoint = profile.endpoint
    s = settings or ModelSettings()
    supported = _SUPPORTED.get(endpoint.kind, frozenset())
    out: dict[str, Resolved] = {}
    for name in MODEL_SETTING_NAMES:
        value = getattr(s, name)
        mine = value is not None
        if name == "max_output_tokens" and value is None:
            value = profile.max_output_tokens
        elif name == "reasoning_effort" and value is None and isinstance(endpoint, OpenAICompatibleEndpoint):
            value = endpoint.reasoning_effort
        if value is None:
            out[name] = Resolved(name, "unset")
        elif mine and name in dropped:
            out[name] = Resolved(name, "rejected", value, _wire(profile, name), True)
        elif mine and name not in supported:
            out[name] = Resolved(name, "ignored", value, None, True)
        else:
            out[name] = Resolved(name, "sent", value, _wire(profile, name), mine)
    for key, value in s.extra.items():
        if key in dropped:
            out[key] = Resolved(key, "rejected", value, _wire(profile, key, extra=True), True)
        elif profile.endpoint.kind not in _SUPPORTED:
            out[key] = Resolved(key, "ignored", value, None, True)
        else:
            out[key] = Resolved(key, "sent", value, _wire(profile, key, extra=True), True)
    return out


def sent_extras(resolved: dict[str, Resolved]) -> dict[str, JsonValue]:
    """The `extra` entries to merge into the request (by their bare key)."""
    return {k: r.value for k, r in resolved.items() if k not in MODEL_SETTING_NAMES and r.status == "sent"}


def _names_in(text: str, name: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text, re.IGNORECASE) is not None


def rejected_settings(resolved: dict[str, Resolved], status: int | None, text: str) -> list[Resolved]:
    """The settings the agent sent that a provider 4xx error names. Conservative: the error must be a client
    error that is not about credentials, quota or timing, and must contain the exact wire name (or the last
    part of a dotted one) of a setting that was actually sent, matched on whole-word boundaries."""
    if status is None or not 400 <= status < 500 or status in (401, 403, 408, 429) or not text:
        return []
    hits = []
    for r in resolved.values():
        if r.status != "sent" or not r.from_agent or not r.wire_name:
            continue
        if any(_names_in(text, n) for n in {r.wire_name, r.wire_name.rsplit(".", 1)[-1]}):
            hits.append(r)
    return hits
