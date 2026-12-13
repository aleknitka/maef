from ..credentials import CredentialError, Credentials
from ..egress import EgressPolicy
from ..model_settings import resolve, sent_extras
from ..models import AnthropicEndpoint, ModelEndpointProfile, ModelSettings, ServedModel
from .base import (
    Message,
    ModelResponse,
    ToolCall,
    ToolSpec,
    grouped,
    normalise_stop,
    short_str,
    token_count,
)
from .http import post_json

_STOP = {"end_turn": "end_turn", "tool_use": "tool_use", "max_tokens": "max_tokens"}


def _wire_messages(messages: list[Message]) -> list[dict]:
    out = []
    for role, batch in grouped(messages):
        if role == "tool":
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": m.tool_call_id,
                            "content": m.text,
                            "is_error": m.is_error,
                        }
                        for m in batch
                    ],
                }
            )
            continue
        for m in batch:
            if m.role == "assistant" and m.tool_calls:
                blocks = ([{"type": "text", "text": m.text}] if m.text else []) + [
                    {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in m.tool_calls
                ]
                out.append({"role": "assistant", "content": blocks})
            else:
                out.append({"role": m.role, "content": m.text})
    return out


class AnthropicAdapter:
    """Anthropic Messages API."""

    def __init__(
        self, profile: ModelEndpointProfile, credentials: Credentials, sleep=None, policy: EgressPolicy | None = None
    ):
        endpoint = profile.endpoint
        if not isinstance(endpoint, AnthropicEndpoint):
            raise TypeError(f"Profile {profile.id} is not an anthropic profile")
        self.profile = profile
        self._endpoint = endpoint
        self._credentials = credentials
        self._policy = policy or EgressPolicy()
        self._extra = {"sleep": sleep} if sleep else {}

    def build_request(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_output_tokens: int,
        settings: ModelSettings | None = None,
        dropped: frozenset[str] = frozenset(),
    ) -> dict:
        """The exact JSON body of one Messages call. Pure: no credentials, no network."""
        body = {
            "model": self._endpoint.model_id,
            "max_tokens": max_output_tokens,
            "system": system,
            "messages": _wire_messages(messages),
        }
        resolved = resolve(self.profile, settings, dropped)
        for name, r in resolved.items():
            if r.status == "sent" and name in ("temperature", "top_p"):
                body[name] = r.value
        body.update(sent_extras(resolved))
        if tools:
            body["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tools
            ]
        return body

    def converse(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_output_tokens: int,
        timeout_seconds: float,
        settings: ModelSettings | None = None,
        dropped: frozenset[str] = frozenset(),
    ) -> ModelResponse:
        ep = self._endpoint
        key = self._credentials.resolve(self.profile.credential_ref)
        if key is None:
            raise CredentialError("missing_credential:anthropic")
        body = self.build_request(
            system=system,
            messages=messages,
            tools=tools,
            max_output_tokens=max_output_tokens,
            settings=settings,
            dropped=dropped,
        )
        reply = post_json(
            f"{ep.base_url}/v1/messages",
            {"x-api-key": key.reveal(), "anthropic-version": "2023-06-01"},
            body,
            timeout=timeout_seconds,
            policy=self._policy,
            allow_loopback=ep.is_loopback,
            allow_private=ep.allow_private_network,
            max_retries=self.profile.max_retries,
            **self._extra,
        )
        calls = tuple(
            ToolCall(b["id"], b["name"], b["input"])
            if isinstance(b.get("input"), dict)
            else ToolCall(b["id"], b["name"], {}, parse_error="invalid_arguments")
            for b in reply["content"]
            if b.get("type") == "tool_use"
        )
        usage = reply["usage"]
        cache_read = token_count(usage.get("cache_read_input_tokens"))
        cache_write = token_count(usage.get("cache_creation_input_tokens"))
        return ModelResponse(
            tool_calls=calls,
            text="".join(b.get("text", "") for b in reply["content"] if b.get("type") == "text"),
            stop_reason=normalise_stop(reply["stop_reason"], _STOP),
            # Anthropic's input_tokens excludes cache reads and writes; normalise to include them.
            input_tokens=usage["input_tokens"] + cache_read + cache_write,
            output_tokens=usage["output_tokens"],
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            served=ServedModel(model_id=short_str(reply.get("model"))),
        )
