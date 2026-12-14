"""The OpenAI Responses API (`POST /v1/responses`) on the model proxy, for Codex (`wire_api = "responses"`).

This module only translates. The request becomes the same `(system, messages, tool specs, cap)` the chat-completions
path hands to `ModelAccountant.call`, and the `ModelResponse` that comes back is rendered as a Responses object or as
its server-sent events, so accounting, events, transcript, budget refusals and cancellation are the shared code's.

Choices:
- `instructions` and any `system`/`developer` input messages become the system prompt, joined by a blank line.
- Only function tools are supported (Responses tools are flat: `{"type": "function", "name", ...}`); built-in tools
  such as `local_shell` are a 400, since the model adapters cannot run them. Two kinds Codex always sends are dropped
  and named in `ignored` instead (`tools.namespace`, `tools.web_search`): namespaces group Codex's own sub-agent and
  goal tools, which the adapters cannot address by namespace, and hosted web search cannot run behind the proxy.
- `reasoning` input items are dropped (their encrypted content cannot be replayed) and noted in `ignored`.
- Parameters the proxy does not honour (sampling, `reasoning`, `store`, `tool_choice`, ...) are ignored and named,
  like on the chat path. `max_output_tokens` may only narrow the run's cap.
- Streaming is answered from the complete adapter response, like chat: every event is emitted after the call.
"""

import dataclasses
import json
import uuid
from collections.abc import Iterator
from typing import Any

from .adapters.base import Message, ModelResponse, ToolCall, ToolSpec
from .proxy import BadRequest

_HONOURED = frozenset({"model", "instructions", "input", "tools", "max_output_tokens", "stream"})
_DROPPED_TOOLS = frozenset({"namespace", "web_search"})
_TEXT_PARTS = ("input_text", "output_text", "text")


def _text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in _TEXT_PARTS and isinstance(part.get("text"), str):
                parts.append(part["text"])
            else:
                raise BadRequest("only text content parts are supported")
        return "".join(parts)
    raise BadRequest("content must be a string or a list of text parts")


def _arguments(raw: Any) -> tuple[dict, str | None]:
    if raw is None or raw == "":
        return {}, None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}, "invalid_arguments"
    if not isinstance(raw, dict):
        return {}, "invalid_arguments"
    return raw, None


def _item(raw: Any, system: list[str], messages: list[Message], ignored: set[str]) -> None:
    if not isinstance(raw, dict):
        raise BadRequest("each input item must be an object")
    kind = raw.get("type") or ("message" if "role" in raw else None)
    if kind == "message":
        role, text = raw.get("role"), _text(raw.get("content"))
        if role in ("system", "developer"):
            system.append(text)
        elif role == "user":
            messages.append(Message("user", text))
        elif role == "assistant":
            messages.append(Message("assistant", text))
        else:
            raise BadRequest(f"unsupported message role: {role!r}")
    elif kind == "function_call":
        call_id, name = raw.get("call_id"), raw.get("name")
        if not isinstance(call_id, str) or not isinstance(name, str):
            raise BadRequest("a function_call item needs a call_id and a name")
        arguments, error = _arguments(raw.get("arguments"))
        call = ToolCall(call_id, name, arguments, parse_error=error)
        if messages and messages[-1].role == "assistant":  # one assistant turn: its text and all its calls
            last = messages[-1]
            messages[-1] = dataclasses.replace(last, tool_calls=(*last.tool_calls, call))
        else:
            messages.append(Message("assistant", "", (call,)))
    elif kind == "function_call_output":
        if not isinstance(raw.get("call_id"), str):
            raise BadRequest("a function_call_output item needs a call_id")
        messages.append(Message("tool", _text(raw.get("output")), tool_call_id=raw["call_id"]))
    elif kind == "reasoning":
        ignored.add("input.reasoning")
    else:
        raise BadRequest(f"unsupported input item: {kind!r}")


def translate_responses_request(body: Any) -> tuple[str, list[Message], list[ToolSpec], int | None, bool, list[str]]:
    """(system, messages, tool specs, client max tokens, stream, ignored parameter names)."""
    if not isinstance(body, dict):
        raise BadRequest("the request body must be a JSON object")
    system: list[str] = []
    instructions = body.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str):
            raise BadRequest("instructions must be a string")
        if instructions:
            system.append(instructions)
    raw_input, messages, ignored = body.get("input"), [], set()
    if isinstance(raw_input, str):
        messages.append(Message("user", raw_input))
    elif isinstance(raw_input, list) and raw_input:
        for raw in raw_input:
            _item(raw, system, messages, ignored)
    else:
        raise BadRequest("input must be a string or a non-empty list of items")
    if not messages:
        raise BadRequest("input holds no messages")
    specs: list[ToolSpec] = []
    tools = body.get("tools") or []
    if not isinstance(tools, list):
        raise BadRequest("tools must be a list")
    for tool in tools:
        if isinstance(tool, dict) and tool.get("type") in _DROPPED_TOOLS:
            ignored.add(f"tools.{tool['type']}")
            continue
        if not isinstance(tool, dict) or tool.get("type") != "function":
            kind = tool.get("type") if isinstance(tool, dict) else tool
            raise BadRequest(f"only function tools are supported, not {kind!r}")
        if not isinstance(tool.get("name"), str):
            raise BadRequest("a function tool needs a name")
        schema = tool.get("parameters")
        specs.append(
            ToolSpec(
                tool["name"], tool.get("description") or "", schema if isinstance(schema, dict) else {"type": "object"}
            )
        )
    cap = body.get("max_output_tokens")
    if cap is not None and (type(cap) is not int or cap <= 0):
        raise BadRequest("max_output_tokens must be a positive integer")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise BadRequest("stream must be a boolean")
    names = {k for k in body if k not in _HONOURED} | ignored
    if body.get("tool_choice") in (None, "auto"):
        names.discard("tool_choice")
    return "\n\n".join(system), messages, specs, cap, stream, sorted(names)


# --- response translation ---


def _responses_usage(r: ModelResponse) -> dict:
    return {
        "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
        "total_tokens": r.input_tokens + r.output_tokens,
        "input_tokens_details": {"cached_tokens": r.cache_read_tokens},
        "output_tokens_details": {"reasoning_tokens": r.reasoning_tokens},
    }


def _output(r: ModelResponse) -> list[dict]:
    output: list[dict] = []
    if r.text:
        output.append(
            {
                "type": "message",
                "id": f"msg_{uuid.uuid4().hex}",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": r.text, "annotations": []}],
            }
        )
    for call in r.tool_calls:
        output.append(
            {
                "type": "function_call",
                "id": f"fc_{uuid.uuid4().hex}",
                "call_id": call.id,
                "name": call.name,
                "arguments": json.dumps(call.arguments),
                "status": "completed",
            }
        )
    return output


def _response(r: ModelResponse, fallback_model: str, response_id: str, created: int, output: list[dict]) -> dict:
    incomplete = r.stop_reason == "max_tokens"
    return {
        "id": response_id,
        "object": "response",
        "created_at": created,
        "status": "incomplete" if incomplete else "completed",
        "incomplete_details": {"reason": "max_output_tokens"} if incomplete else None,
        "error": None,
        "model": r.model or fallback_model,
        "output": output,
        "usage": _responses_usage(r),
    }


def responses_body(r: ModelResponse, fallback_model: str, response_id: str, created: int) -> dict:
    return _response(r, fallback_model, response_id, created, _output(r))


def responses_events(r: ModelResponse, fallback_model: str, response_id: str, created: int) -> Iterator[str]:
    """SSE lines for one complete response, in the order the Responses API streams them."""
    final = responses_body(r, fallback_model, response_id, created)
    seq = -1

    def event(type: str, **data) -> str:
        nonlocal seq
        seq += 1
        return f"event: {type}\ndata: {json.dumps({'type': type, 'sequence_number': seq, **data})}\n\n"

    shell = {**final, "status": "in_progress", "incomplete_details": None, "output": [], "usage": None}
    yield event("response.created", response=shell)
    yield event("response.in_progress", response=shell)
    for index, item in enumerate(final["output"]):
        at = {"output_index": index, "item_id": item["id"]}
        if item["type"] == "message":
            part = item["content"][0]
            empty = {**part, "text": ""}
            yield event(
                "response.output_item.added", output_index=index, item={**item, "status": "in_progress", "content": []}
            )
            yield event("response.content_part.added", **at, content_index=0, part=empty)
            yield event("response.output_text.delta", **at, content_index=0, delta=part["text"], logprobs=[])
            yield event("response.output_text.done", **at, content_index=0, text=part["text"], logprobs=[])
            yield event("response.content_part.done", **at, content_index=0, part=part)
        else:
            yield event(
                "response.output_item.added",
                output_index=index,
                item={**item, "status": "in_progress", "arguments": ""},
            )
            yield event("response.function_call_arguments.delta", **at, delta=item["arguments"])
            yield event("response.function_call_arguments.done", **at, name=item["name"], arguments=item["arguments"])
        yield event("response.output_item.done", output_index=index, item=item)
    yield event("response.incomplete" if final["status"] == "incomplete" else "response.completed", response=final)
