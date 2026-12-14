"""The model proxy: an OpenAI-compatible endpoint through which a harness reaches the run's one model.

A harness running inside the sandbox holds a per-run key and nothing else: MAEF keeps the provider credential,
the model and the budget. Every request goes through the same `ModelAccountant` the built-in loop uses, so the
events, usage, transcript records, provider-pin check and budget are identical whichever way a call arrives.

Choices:
- Auth is `Authorization: Bearer <run key>`, or `x-api-key: <run key>` for the Anthropic SDKs. Keys are 32
  random bytes (urlsafe), compared in constant time, valid only while the run is attached (between `attach` and
  `detach`) and never logged or put in an event.
- The client's `model` is ignored: the run's profile decides the model. `GET /v1/models` lists that one model.
- Client sampling parameters (temperature, top_p, seed, reasoning_effort, ...) are NOT forwarded: the agent's
  `runtime.model` settings apply, so a harness cannot change the factor under test. Their names are recorded as
  `client_params_ignored` on the `model.request` event. `tool_choice` has no neutral equivalent and is ignored too.
- The client's `max_tokens` / `max_completion_tokens` may only narrow the run's output cap.
- A call that does not fit the remaining reservation, or arrives after the budget is spent, gets HTTP 429
  (`budget_exhausted`); after cancellation, HTTP 403 (`run_not_active`); with an unknown or revoked key, 401. In
  none of these cases does the call reach the adapter. A refusal is recorded as a `model.refused` event (the
  `budget.*` event types are reserved for the ledger, and a worker's sink may not write them).
- The adapters do not stream upstream yet: `stream: true` is answered from the complete adapter response, as
  `chat.completion.chunk` events followed by `data: [DONE]` (usage rides on the final chunk).
- A tool call whose arguments the model sent as invalid JSON reaches the client as `{}` (the original text is not kept).
- The OpenAI Responses shape (`POST /v1/responses`, for Codex; function tools only) is translated in
  responses_api.py onto the same adapter, accounting and transcript.
- The Anthropic Messages shape (`POST /v1/messages`, for Claude Code and other Anthropic SDK clients) is
  translated onto the same adapter, accounting and transcript; `POST /v1/messages/count_tokens` is a character
  estimate and never calls the model. Errors on those routes are Anthropic-shaped.

- `POST /mcp/<server id>` (H.5, see mcp_bridge.py) offers the run's MCP tool sets to the harness under the same key.

`serve_proxy` takes an explicit host and has no default: binding every interface is a decision the caller makes.
"""

import hmac
import json
import os
import secrets
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .adapters.base import Message, ModelAdapter, ModelResponse, ToolCall, ToolSpec
from .credentials import Credentials
from .mcp_bridge import PARSE_ERROR, PARSE_ERROR_RESPONSE, McpBridge, parse_body
from .model_call import CallOutcome, ModelAccountant
from .models import ModelEndpointProfile, OpenAICompatibleEndpoint

KEY_BYTES = 32
MAX_BODY_BYTES = 16 * 1024 * 1024
KEY_ENV = "MAEF_RUN_KEY"
# Request fields the proxy honours. Anything else on the request is ignored and its name recorded.
_HONOURED = frozenset({"model", "messages", "tools", "max_tokens", "max_completion_tokens", "stream", "stream_options"})
_FINISH = {"end_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length"}
_BUDGET_REFUSALS = {"tokens_exhausted": "insufficient_quota"}


class BadRequest(Exception):
    """The request is not a chat completion this proxy can translate."""


def error_body(message: str, type: str, code: str) -> dict:
    return {"error": {"message": message, "type": type, "param": None, "code": code}}


def _error(status: int, message: str, type: str, code: str) -> JSONResponse:
    return JSONResponse(error_body(message, type, code), status_code=status)


# --- request translation ---


def _text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                parts.append(part["text"])
            else:
                raise BadRequest("only text content parts are supported")
        return "".join(parts)
    raise BadRequest("message content must be a string or a list of text parts")


def _tool_call(index: int, raw: Any) -> ToolCall:
    fn = raw.get("function") if isinstance(raw, dict) else None
    if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
        raise BadRequest("tool_calls entries need a function with a name")
    args, error = fn.get("arguments"), None
    if args is None or args == "":
        args = {}
    elif isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args, error = {}, "invalid_arguments"
    if not isinstance(args, dict):
        args, error = {}, "invalid_arguments"
    return ToolCall(id=raw.get("id") or f"call_{index}", name=fn["name"], arguments=args, parse_error=error)


def translate_request(body: Any) -> tuple[str, list[Message], list[ToolSpec], int | None, bool, list[str]]:
    """(system, messages, tool specs, client max tokens, stream, ignored parameter names)."""
    if not isinstance(body, dict):
        raise BadRequest("the request body must be a JSON object")
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise BadRequest("messages must be a non-empty list")
    system: list[str] = []
    messages: list[Message] = []
    for raw in raw_messages:
        if not isinstance(raw, dict):
            raise BadRequest("each message must be an object")
        role = raw.get("role")
        if role in ("system", "developer"):
            system.append(_text(raw.get("content")))
        elif role == "user":
            messages.append(Message("user", _text(raw.get("content"))))
        elif role == "assistant":
            calls = raw.get("tool_calls") or []
            if not isinstance(calls, list):
                raise BadRequest("tool_calls must be a list")
            messages.append(
                Message("assistant", _text(raw.get("content")), tuple(_tool_call(i, c) for i, c in enumerate(calls)))
            )
        elif role == "tool":
            if not isinstance(raw.get("tool_call_id"), str):
                raise BadRequest("a tool message needs a tool_call_id")
            messages.append(Message("tool", _text(raw.get("content")), tool_call_id=raw["tool_call_id"]))
        else:
            raise BadRequest(f"unsupported message role: {role!r}")
    specs: list[ToolSpec] = []
    for tool in body.get("tools") or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or tool.get("type") != "function" or not isinstance(fn.get("name"), str):
            raise BadRequest("tools must be function tools with a name")
        schema = fn.get("parameters")
        specs.append(
            ToolSpec(
                fn["name"], fn.get("description") or "", schema if isinstance(schema, dict) else {"type": "object"}
            )
        )
    cap = body.get("max_completion_tokens", body.get("max_tokens"))
    if cap is not None and (type(cap) is not int or cap <= 0):
        raise BadRequest("max_tokens must be a positive integer")
    ignored = sorted(k for k in body if k not in _HONOURED)
    if body.get("tool_choice") in (None, "auto") and "tool_choice" in ignored:
        ignored.remove("tool_choice")
    return "\n\n".join(system), messages, specs, cap, bool(body.get("stream")), ignored


# --- response translation ---


def _usage(r: ModelResponse) -> dict:
    return {
        "prompt_tokens": r.input_tokens,
        "completion_tokens": r.output_tokens,
        "total_tokens": r.input_tokens + r.output_tokens,
        "prompt_tokens_details": {"cached_tokens": r.cache_read_tokens, "cache_write_tokens": r.cache_write_tokens},
        "completion_tokens_details": {"reasoning_tokens": r.reasoning_tokens},
        **({"cost": r.cost_usd} if r.cost_usd is not None else {}),
    }


def _finish_reason(r: ModelResponse) -> str:
    return _FINISH.get(r.stop_reason) or r.stop_reason.removeprefix("other:")


def _wire_calls(r: ModelResponse) -> list[dict]:
    return [
        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
        for c in r.tool_calls
    ]


def _envelope(r: ModelResponse, fallback_model: str, kind: str, call_id: str, created: int) -> dict:
    served = r.served
    return {
        "id": call_id,
        "object": kind,
        "created": created,
        "model": r.model or fallback_model,
        **({"provider": r.provider} if r.provider else {}),
        **({"system_fingerprint": served.system_fingerprint} if served and served.system_fingerprint else {}),
    }


def completion_body(r: ModelResponse, fallback_model: str, call_id: str, created: int) -> dict:
    message: dict[str, Any] = {"role": "assistant", "content": r.text or None}
    if r.tool_calls:
        message["tool_calls"] = _wire_calls(r)
    if r.reasoning:
        message["reasoning"] = r.reasoning
    return {
        **_envelope(r, fallback_model, "chat.completion", call_id, created),
        "choices": [{"index": 0, "message": message, "finish_reason": _finish_reason(r)}],
        "usage": _usage(r),
    }


def completion_chunks(r: ModelResponse, fallback_model: str, call_id: str, created: int) -> Iterator[str]:
    """SSE lines for one complete response: role, content, tool calls, then a final chunk with finish and usage."""

    def chunk(delta: dict, finish: str | None = None, **extra) -> str:
        data = {
            **_envelope(r, fallback_model, "chat.completion.chunk", call_id, created),
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            **extra,
        }
        return f"data: {json.dumps(data)}\n\n"

    yield chunk({"role": "assistant", "content": ""})
    if r.reasoning:
        yield chunk({"reasoning": r.reasoning})
    if r.text:
        yield chunk({"content": r.text})
    for i, call in enumerate(_wire_calls(r)):
        yield chunk({"tool_calls": [{"index": i, **call}]})
    yield chunk({}, _finish_reason(r), usage=_usage(r))
    yield "data: [DONE]\n\n"


# --- Anthropic Messages translation ---

_MESSAGES_HONOURED = frozenset(
    {"model", "system", "messages", "tools", "max_tokens", "stream", "stream_options", "metadata"}
)
_ANTHROPIC_STOP = {"end_turn": "end_turn", "tool_use": "tool_use", "max_tokens": "max_tokens"}


def _anthropic_error(status: int, message: str, type: str, code: str) -> JSONResponse:
    """An Anthropic-shaped error; `code` is folded into the message when it adds something."""
    text = f"{message} ({code})" if code and code not in message else message
    return JSONResponse({"type": "error", "error": {"type": type, "message": text}}, status_code=status)


def _blocks(content: Any) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list) and all(isinstance(b, dict) for b in content):
        return content
    raise BadRequest("message content must be a string or a list of blocks")


def translate_messages_request(body: Any) -> tuple[str, list[Message], list[ToolSpec], int | None, bool, list[str]]:
    """(system, messages, tool specs, client max tokens, stream, ignored parameter names)."""
    if not isinstance(body, dict):
        raise BadRequest("the request body must be a JSON object")
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise BadRequest("messages must be a non-empty list")
    system_parts = [str(b.get("text") or "") for b in _blocks(body.get("system") or "") if b.get("type") == "text"]
    messages: list[Message] = []
    for raw in raw_messages:
        if not isinstance(raw, dict):
            raise BadRequest("each message must be an object")
        role = raw.get("role")
        if role == "system":  # some clients put the system prompt in the messages list
            system_parts.append(_text(raw.get("content")))
            continue
        if role not in ("user", "assistant"):
            raise BadRequest(f"unsupported message role: {role!r}")
        texts: list[str] = []
        calls: list[ToolCall] = []
        results: list[tuple[str, str]] = []
        for block in _blocks(raw.get("content")):
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text") or ""))
            elif kind == "tool_use" and role == "assistant":
                arguments = block.get("input")
                calls.append(
                    ToolCall(
                        id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                        arguments=arguments if isinstance(arguments, dict) else {},
                    )
                )
            elif kind == "tool_result" and role == "user":
                results.append((str(block.get("tool_use_id") or ""), _text(block.get("content"))))
            elif kind not in ("thinking", "redacted_thinking"):
                raise BadRequest(f"unsupported content block: {kind!r}")
        messages += [Message("tool", content, tool_call_id=call_id) for call_id, content in results]
        if texts or calls:
            messages.append(Message(role, "\n".join(t for t in texts if t), tuple(calls)))
    specs: list[ToolSpec] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise BadRequest("tools must be named")
        schema = tool.get("input_schema")
        specs.append(
            ToolSpec(
                tool["name"], tool.get("description") or "", schema if isinstance(schema, dict) else {"type": "object"}
            )
        )
    cap = body.get("max_tokens")
    if type(cap) is not int or cap <= 0:
        raise BadRequest("max_tokens must be a positive integer")
    ignored = sorted(k for k in body if k not in _MESSAGES_HONOURED)
    if body.get("tool_choice") in (None, {"type": "auto"}) and "tool_choice" in ignored:
        ignored.remove("tool_choice")
    return "\n\n".join(p for p in system_parts if p), messages, specs, cap, bool(body.get("stream")), ignored


def _anthropic_usage(r: ModelResponse) -> dict:
    usage = {"input_tokens": r.input_tokens, "output_tokens": r.output_tokens}
    if r.cache_read_tokens:
        usage["cache_read_input_tokens"] = r.cache_read_tokens
    if r.cache_write_tokens:
        usage["cache_creation_input_tokens"] = r.cache_write_tokens
    return usage


def _anthropic_stop(r: ModelResponse) -> str:
    return _ANTHROPIC_STOP.get(r.stop_reason, "end_turn")


def messages_body(r: ModelResponse, fallback_model: str, call_id: str) -> dict:
    content: list[dict] = []
    if r.text:
        content.append({"type": "text", "text": r.text})
    content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in r.tool_calls]
    return {
        "id": call_id,
        "type": "message",
        "role": "assistant",
        "model": r.model or fallback_model,
        "content": content,
        "stop_reason": _anthropic_stop(r),
        "stop_sequence": None,
        "usage": _anthropic_usage(r),
    }


def messages_events(r: ModelResponse, fallback_model: str, call_id: str) -> Iterator[str]:
    """SSE events for one complete response, in the order the Messages API streams them."""

    def event(kind: str, data: dict) -> str:
        return f"event: {kind}\ndata: {json.dumps(data)}\n\n"

    start = {
        "id": call_id,
        "type": "message",
        "role": "assistant",
        "model": r.model or fallback_model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {**_anthropic_usage(r), "output_tokens": 0},
    }
    yield event("message_start", {"type": "message_start", "message": start})
    index = 0
    if r.text:
        yield event(
            "content_block_start",
            {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
        )
        yield event(
            "content_block_delta",
            {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": r.text}},
        )
        yield event("content_block_stop", {"type": "content_block_stop", "index": index})
        index += 1
    for call in r.tool_calls:
        block = {"type": "tool_use", "id": call.id, "name": call.name, "input": {}}
        yield event("content_block_start", {"type": "content_block_start", "index": index, "content_block": block})
        delta = {"type": "input_json_delta", "partial_json": json.dumps(call.arguments)}
        yield event("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})
        yield event("content_block_stop", {"type": "content_block_stop", "index": index})
        index += 1
    delta = {"stop_reason": _anthropic_stop(r), "stop_sequence": None}
    yield event("message_delta", {"type": "message_delta", "delta": delta, "usage": {"output_tokens": r.output_tokens}})
    yield event("message_stop", {"type": "message_stop"})


# --- sessions ---


@dataclass
class ProxySession:
    """One run's door to the model. Created with its key; the key works only between `attach` and `detach`."""

    run_id: str
    upstream: ModelAdapter
    key: str = field(default_factory=lambda: secrets.token_urlsafe(KEY_BYTES), repr=False)
    registry: "ProxyRegistry | None" = field(default=None, repr=False)
    _acct: ModelAccountant | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _bridge: McpBridge | None = field(default=None, repr=False)
    _mcp_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def attach_mcp(self, bridge: McpBridge) -> None:
        """Offer the run's MCP tool sets at `/mcp/<server id>` (H.5), under the same run key."""
        self._bridge = bridge

    def attach(self, accountant: ModelAccountant) -> None:
        self._acct = accountant

    def detach(self) -> None:
        """The run ended: the key is revoked. No new request finds the session, and a call already in flight is
        waited for (it holds the session lock), so nothing is accounted or appended after `detach` returns."""
        if self.registry is not None:
            self.registry.close(self.run_id)
        with self._lock:
            self._acct = None
        with self._mcp_lock:  # a tool call in flight is finished and recorded before the run's end is
            self._bridge = None

    def handle_mcp(self, server: str, body: Any) -> Response:
        """Answer one MCP JSON-RPC message for `server` (blocking; run it in a worker thread). Refused with 403 once
        the run was cancelled or ended, 404 for a server the run does not have."""
        with self._mcp_lock:
            acct, bridge = self._acct, self._bridge
            if acct is None or bridge is None:
                return _error(401, "The run key is not valid.", "invalid_request_error", "invalid_api_key")
            if server not in bridge.servers():
                return _error(404, "The run has no such MCP server.", "invalid_request_error", "unknown_server")
            if acct.ended is not None or acct.guard.cancelled():
                return _error(403, "The run is not active.", "permission_error", "run_not_active")
            if body is PARSE_ERROR:
                return JSONResponse(PARSE_ERROR_RESPONSE, status_code=400)
            response = bridge.handle(server, body, acct)
        if response is None:
            return Response(status_code=202)
        return JSONResponse(response)

    @property
    def active(self) -> bool:
        return self._acct is not None

    @property
    def model_id(self) -> str:
        acct = self._acct
        if acct is None:
            return ""
        endpoint = acct.profile.endpoint
        return getattr(endpoint, "model_id", None) or acct.profile.id

    def handle(self, body: Any) -> Response:
        """Translate, account and answer one chat completion (blocking; run it in a worker thread)."""
        result = self._call(translate_request, body, _error)
        if isinstance(result, Response):
            return result
        response, stream = result
        call_id = response.response_id or f"chatcmpl-{uuid.uuid4().hex}"
        created, fallback = int(time.time()), self.model_id
        if stream:
            return StreamingResponse(
                completion_chunks(response, fallback, call_id, created), media_type="text/event-stream"
            )
        return JSONResponse(completion_body(response, fallback, call_id, created))

    def handle_responses(self, body: Any) -> Response:
        """Translate, account and answer one OpenAI Responses request (blocking; run it in a worker thread)."""
        from . import responses_api  # it imports BadRequest from here

        result = self._call(responses_api.translate_responses_request, body, _error)
        if isinstance(result, Response):
            return result
        response, stream = result
        args = (response, self.model_id, response.response_id or f"resp_{uuid.uuid4().hex}", int(time.time()))
        if stream:
            return StreamingResponse(responses_api.responses_events(*args), media_type="text/event-stream")
        return JSONResponse(responses_api.responses_body(*args))

    def handle_messages(self, body: Any) -> Response:
        """Translate, account and answer one Anthropic Messages request (blocking; run it in a worker thread)."""
        result = self._call(translate_messages_request, body, _anthropic_error)
        if isinstance(result, Response):
            return result
        response, stream = result
        call_id = response.response_id or f"msg_{uuid.uuid4().hex}"
        if stream:
            return StreamingResponse(messages_events(response, self.model_id, call_id), media_type="text/event-stream")
        return JSONResponse(messages_body(response, self.model_id, call_id))

    def _call(self, translate, body: Any, shape) -> Response | tuple[ModelResponse, bool]:
        """Translate, check the key and make the call under the lock: an error response, or the reply and stream."""
        try:
            system, messages, specs, client_cap, stream, ignored = translate(body)
        except BadRequest as exc:
            return shape(400, str(exc), "invalid_request_error", "invalid_request")
        with self._lock:
            acct = self._acct
            if acct is None:
                return shape(401, "The run key is not valid.", "invalid_request_error", "invalid_api_key")
            extra = {"client_params_ignored": ignored} if ignored else None
            outcome = acct.call(
                self.upstream, system, messages, specs, max_output_tokens=client_cap, request_extra=extra
            )
            if outcome.stop:
                return self._refuse(acct, outcome, shape)
            if outcome.response is None or outcome.failure:
                return self._failure(outcome, shape)
        return outcome.response, stream

    def _refuse(self, acct: ModelAccountant, outcome: CallOutcome, shape) -> JSONResponse:
        stop = outcome.stop or ""
        if stop == "cancelled":
            acct.sink.append("model.refused", {"turn": outcome.turn, "code": "run_not_active", "stop": stop})
            return shape(403, "The run was cancelled.", "permission_error", "run_not_active")
        kind = _BUDGET_REFUSALS.get(stop, "rate_limit_exceeded")
        acct.sink.append("model.refused", {"turn": outcome.turn, "code": "budget_exhausted", "stop": stop})
        return shape(429, "The run's budget does not allow another model call.", kind, "budget_exhausted")

    def _failure(self, outcome: CallOutcome, shape) -> JSONResponse:
        # The accountant already recorded `model.error`; the client sees the class of failure only.
        if outcome.failure == "setting_rejected":
            return shape(
                400, "The provider rejected a configured model setting.", "invalid_request_error", outcome.failure
            )
        code = outcome.failure or "provider_error"
        return shape(502, "The model provider failed the call.", "api_error", code)


class ProxyRegistry:
    """The run keys the proxy currently honours."""

    def __init__(self) -> None:
        self._sessions: dict[str, ProxySession] = {}
        self._lock = threading.Lock()

    def open(self, run_id: str, upstream: ModelAdapter) -> ProxySession:
        session = ProxySession(run_id, upstream, registry=self)
        with self._lock:
            self._sessions[run_id] = session
        return session

    def close(self, run_id: str) -> None:
        with self._lock:
            self._sessions.pop(run_id, None)

    def find(self, key: str) -> ProxySession | None:
        """The active session holding `key`. Every candidate is compared in constant time."""
        with self._lock:
            sessions = list(self._sessions.values())
        found = None
        for session in sessions:
            if hmac.compare_digest(session.key.encode(), key.encode()) and session.active:
                found = session
        return found


# --- the app ---


def _session_for(registry: ProxyRegistry, request: Request, shape=_error) -> ProxySession | JSONResponse:
    header = request.headers.get("authorization", "")
    scheme, _, key = header.partition(" ")
    keys = [key.strip()] if scheme.lower() == "bearer" and key.strip() else []
    if request.headers.get("x-api-key"):  # the Anthropic SDKs' header
        keys.append(request.headers["x-api-key"].strip())
    session = next((found for k in keys if (found := registry.find(k))), None)
    if session is None:
        response = shape(401, "Invalid or missing run key.", "invalid_request_error", "invalid_api_key")
        response.headers["WWW-Authenticate"] = "Bearer"
        return response
    return session


async def _read_body(request: Request, shape) -> tuple[Any, Response | None]:
    """(parsed body, error response): refuse an oversized body before reading it into memory."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return None, shape(413, "The request is too large.", "invalid_request_error", "request_too_large")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return None, shape(413, "The request is too large.", "invalid_request_error", "request_too_large")
    try:
        return json.loads(raw), None
    except ValueError:
        return None, shape(400, "The request body is not valid JSON.", "invalid_request_error", "invalid_request")


def make_proxy_app(registry: ProxyRegistry) -> Starlette:
    async def chat_completions(request: Request) -> Response:
        session = _session_for(registry, request)
        if isinstance(session, JSONResponse):
            return session
        body, error = await _read_body(request, _error)
        if error is not None:
            return error
        return await run_in_threadpool(session.handle, body)

    async def mcp_endpoint(request: Request) -> Response:
        session = _session_for(registry, request)
        if isinstance(session, JSONResponse):
            return session
        if request.method != "POST":  # stateless: no server-initiated stream, no session to delete
            return Response(status_code=405, headers={"Allow": "POST"})
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return _error(413, "The request is too large.", "invalid_request_error", "request_too_large")
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return _error(413, "The request is too large.", "invalid_request_error", "request_too_large")
        return await run_in_threadpool(session.handle_mcp, request.path_params["server_id"], parse_body(raw))

    async def responses(request: Request) -> Response:
        session = _session_for(registry, request)
        if isinstance(session, JSONResponse):
            return session
        body, error = await _read_body(request, _error)
        if error is not None:
            return error
        return await run_in_threadpool(session.handle_responses, body)

    async def messages(request: Request) -> Response:
        session = _session_for(registry, request, _anthropic_error)
        if isinstance(session, JSONResponse):
            return session
        body, error = await _read_body(request, _anthropic_error)
        if error is not None:
            return error
        return await run_in_threadpool(session.handle_messages, body)

    async def count_tokens(request: Request) -> Response:
        session = _session_for(registry, request, _anthropic_error)
        if isinstance(session, JSONResponse):
            return session
        body, error = await _read_body(request, _anthropic_error)
        if error is not None:
            return error
        # A cheap estimate (4 characters per token), never a model call; it only sizes the prompt.
        text = json.dumps([body.get("system"), body.get("messages"), body.get("tools")])
        return JSONResponse({"input_tokens": max(1, len(text) // 4)})

    async def models(request: Request) -> Response:
        session = _session_for(registry, request)
        if isinstance(session, JSONResponse):
            return session
        entry = {"id": session.model_id, "object": "model", "created": 0, "owned_by": "maef"}
        return JSONResponse({"object": "list", "data": [entry]})

    return Starlette(
        routes=[
            Route("/v1/chat/completions", chat_completions, methods=["POST"]),
            Route("/v1/responses", responses, methods=["POST"]),
            Route("/v1/messages", messages, methods=["POST"]),
            Route("/v1/messages/count_tokens", count_tokens, methods=["POST"]),
            Route("/v1/models", models, methods=["GET"]),
            Route("/mcp/{server_id}", mcp_endpoint, methods=["POST", "GET", "DELETE"]),
        ]
    )


# --- serving and the loop's client ---


class ProxyServer:
    """A running proxy on one socket. `stop()` shuts it down."""

    def __init__(self, server: uvicorn.Server, thread: threading.Thread, host: str, port: int, path: str | None = None):
        self._server, self._thread, self.host, self.port, self.path = server, thread, host, port, path

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


def serve_proxy(app: Starlette, host: str, port: int) -> ProxyServer:
    """Serve `app` on host:port in a background thread (port 0 picks a free one). `host` is required: pass
    "127.0.0.1" for the machine only; "0.0.0.0" must be asked for by name."""
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    return ProxyServer(server, thread, host, sock.getsockname()[1])


def serve_proxy_unix(app: Starlette, path: str) -> ProxyServer:
    """Serve `app` on a Unix socket at `path` (mode 0600, so only the worker's uid can connect). No TCP listener.
    The caller owns the directory and removes it; an existing file at `path` is an error."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    os.chmod(path, 0o600)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    return ProxyServer(server, thread, "unix", 0, path)


def proxy_client(profile: ModelEndpointProfile, session: ProxySession, base_url: str):
    """An OpenAI-compatible adapter that talks to the proxy with the run key, for the built-in loop's
    `via_proxy` mode. It has no retries (the upstream adapter keeps its own), no pin and no settings."""
    from .adapters.openai_compatible import OpenAICompatibleAdapter

    upstream = profile.endpoint
    endpoint = OpenAICompatibleEndpoint(
        kind="openai-compatible",
        base_url=base_url,
        model_id=getattr(upstream, "model_id", None) or profile.id,
        token_param=getattr(upstream, "token_param", "max_tokens"),
    )
    client_profile = profile.model_copy(
        update={
            "endpoint": endpoint,
            "api_dialect": "openai-compatible",
            "credential_ref": f"env:{KEY_ENV}",
            "max_retries": 0,
            "provider_pin": None,
        }
    )
    return OpenAICompatibleAdapter(client_profile, Credentials({KEY_ENV: session.key}))
