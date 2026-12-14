"""MCP for an external harness (H.5): the worker's own MCP tool sets, offered to the harness over streamable HTTP.

The MCP servers of a run are the same containers the built-in loop uses: each runs in its own sandbox (its manifest's
network, behind its own egress proxy when it is `allowlist`), started by the worker after the same manifest and secret
checks. The harness container has no route to them and none to the host: its only way out is the relay to the worker's
model proxy. So the worker mediates: the proxy app serves `POST /mcp/<server id>` (Bearer run key, the same key as the
model), and each request is answered from the run's `McpToolSet` for that server. Nothing a server sends reaches the
harness unfiltered (descriptions are sanitised and results capped by the tool set, exactly as for the built-in loop).

Every `tools/call` is recorded like the built-in loop records a tool call: `tool.call` and `tool.result` events (with
the `server` id) and, when the run records a transcript, a `tool` record. Arguments and results are never logged.
Calls are refused once the run is cancelled or over. The transport is stateless: JSON answers, no sessions, no
server-initiated streams (GET and DELETE are 405).
"""

import json
import threading
from typing import Any

from .mcp import PROTOCOL_VERSION, McpToolSet
from .model_call import ModelAccountant, size_of

SERVER_INFO = {"name": "maef-mcp-bridge", "version": "1"}
_PARSE_ERROR, _INVALID_REQUEST, _METHOD_NOT_FOUND, _INVALID_PARAMS = -32700, -32600, -32601, -32602


def _error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class McpBridge:
    """The MCP tool sets of one run, by server id. Thread-safe: calls to one server are serialised (a tool set owns one
    stdio pipe)."""

    def __init__(self, sets: dict[str, McpToolSet]):
        self._sets = dict(sets)
        self._locks = {server: threading.Lock() for server in self._sets}

    def servers(self) -> list[str]:
        return sorted(self._sets)

    def handle(self, server: str, message: Any, acct: ModelAccountant) -> dict | None:
        """The JSON-RPC response to one message, or None for a notification (answered 202 with no body)."""
        if server not in self._sets:
            return _error(message.get("id") if isinstance(message, dict) else None, _INVALID_REQUEST, "unknown_server")
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or not isinstance(message.get("method"), str)
        ):
            return _error(None, _INVALID_REQUEST, "invalid_request")
        method, params = message["method"], message.get("params")
        if "id" not in message:
            return None  # notifications/initialized, notifications/cancelled, ...
        request_id = message["id"]
        if isinstance(request_id, bool) or not isinstance(request_id, int | str):
            return _error(None, _INVALID_REQUEST, "invalid_request")
        if params is not None and not isinstance(params, dict):
            return _error(request_id, _INVALID_PARAMS, "invalid_params")
        params = params or {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if isinstance(asked, str) and asked else PROTOCOL_VERSION
            result: dict = {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {
                "tools": [
                    {"name": s.name, "description": s.description, "inputSchema": s.input_schema}
                    for s in self._sets[server].specs()
                ]
            }
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return _error(request_id, _INVALID_PARAMS, "invalid_params")
            result = self._call(server, request_id, name, arguments, acct)
        else:
            return _error(request_id, _METHOD_NOT_FOUND, "method_not_found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _call(self, server: str, request_id: Any, name: str, arguments: dict, acct: ModelAccountant) -> dict:
        tool_set, sink = self._sets[server], acct.sink
        turn = acct.guard.turns
        sink.append("tool.call", {"turn": turn, "name": name, "argument_bytes": size_of(arguments), "server": server})
        started = acct.clock()
        with self._locks[server]:
            result = tool_set.invoke(name, arguments)
        duration_ms = int((acct.clock() - started) * 1000)
        sink.append(
            "tool.result",
            {
                "turn": turn,
                "name": name,
                "result_bytes": len(result.content.encode()),
                "is_error": result.is_error,
                "duration_ms": duration_ms,
                "server": server,
            },
        )
        if acct.record_transcript:
            acct.records.append(
                {
                    "type": "tool",
                    "turn": turn,
                    "t": acct.elapsed(),
                    "duration_ms": duration_ms,
                    "id": str(request_id),
                    "name": name,
                    "arguments": arguments,
                    "content": result.content,
                    "is_error": result.is_error,
                }
            )
        return {"content": [{"type": "text", "text": result.content}], "isError": result.is_error}


def parse_body(raw: bytes) -> Any:
    """The JSON of a request body, or the sentinel `PARSE_ERROR`."""
    try:
        return json.loads(raw)
    except ValueError:
        return PARSE_ERROR


PARSE_ERROR = object()
PARSE_ERROR_RESPONSE = _error(None, _PARSE_ERROR, "parse_error")
