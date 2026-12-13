from ..model_settings import BEDROCK_EXTRA, resolve, sent_extras
from ..models import BedrockEndpoint, ModelEndpointProfile, ModelSettings, ServedModel
from .base import (
    Message,
    ModelResponse,
    ToolCall,
    ToolSpec,
    grouped,
    normalise_stop,
    token_count,
)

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
                            "toolResult": {
                                "toolUseId": m.tool_call_id,
                                "content": [{"text": m.text}],
                                "status": "error" if m.is_error else "success",
                            }
                        }
                        for m in batch
                    ],
                }
            )
            continue
        for m in batch:
            blocks: list[dict] = [{"text": m.text}] if m.text else []
            blocks += [{"toolUse": {"toolUseId": c.id, "name": c.name, "input": c.arguments}} for c in m.tool_calls]
            out.append({"role": m.role, "content": blocks})
    return out


class BedrockAdapter:
    """Amazon Bedrock Converse. Credentials come from the default AWS chain (`aws:default-chain`)."""

    def __init__(self, profile: ModelEndpointProfile, client=None):
        if profile.api_dialect != "bedrock-converse":
            raise ValueError(f"Profile {profile.id} is not a bedrock-converse profile")
        if profile.credential_ref != "aws:default-chain":
            raise ValueError(f"Unsupported credential_ref: {profile.credential_ref}")
        endpoint = profile.endpoint
        if not isinstance(endpoint, BedrockEndpoint):
            raise ValueError(f"Profile {profile.id} is not a bedrock profile")
        self.profile = profile
        self._endpoint = endpoint
        self._client = client

    def _get_client(self, timeout_seconds: float):
        if self._client is None:
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:  # optional extra
                raise RuntimeError("Install the 'bedrock' extra: uv sync --extra bedrock") from exc
            self._client = boto3.client(
                "bedrock-runtime",
                region_name=self._endpoint.region,
                config=Config(
                    read_timeout=timeout_seconds,
                    connect_timeout=min(timeout_seconds, 10),
                    retries={"max_attempts": self.profile.max_retries + 1, "mode": "standard"},
                ),
            )
        return self._client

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
        """The exact keyword arguments of one Converse call. Pure: no credentials, no client."""
        kwargs = {}
        resolved = resolve(self.profile, settings, dropped)
        inference = {"maxTokens": max_output_tokens}
        for name, key in (("temperature", "temperature"), ("top_p", "topP")):
            if resolved[name].status == "sent":
                inference[key] = resolved[name].value
        if extras := sent_extras(resolved):
            kwargs[BEDROCK_EXTRA] = extras
        if tools:
            kwargs["toolConfig"] = {
                "tools": [
                    {
                        "toolSpec": {
                            "name": t.name,
                            "description": t.description,
                            "inputSchema": {"json": t.input_schema},
                        }
                    }
                    for t in tools
                ]
            }
        return {
            "modelId": self._endpoint.model_id,
            "system": [{"text": system}],
            "messages": _wire_messages(messages),
            "inferenceConfig": inference,
            **kwargs,
        }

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
        request = self.build_request(
            system=system,
            messages=messages,
            tools=tools,
            max_output_tokens=max_output_tokens,
            settings=settings,
            dropped=dropped,
        )
        reply = self._get_client(timeout_seconds).converse(**request)
        blocks = reply["output"]["message"]["content"]
        usage = reply["usage"]
        cache_read = token_count(usage.get("cacheReadInputTokens"))
        cache_write = token_count(usage.get("cacheWriteInputTokens"))
        return ModelResponse(
            text="".join(b["text"] for b in blocks if "text" in b),
            tool_calls=tuple(
                ToolCall(b["toolUse"]["toolUseId"], b["toolUse"]["name"], b["toolUse"]["input"])
                for b in blocks
                if "toolUse" in b
            ),
            stop_reason=normalise_stop(reply["stopReason"], _STOP),
            # Converse inputTokens excludes cache reads and writes; normalise to include them.
            input_tokens=usage["inputTokens"] + cache_read + cache_write,
            output_tokens=usage["outputTokens"],
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            # Converse reports no served model id (only the requested one, which is not copied here).
            served=ServedModel(),
        )
