"""The model proxy (H.1): OpenAI-shaped answers, auth, budget and cancel refusals, ignored client parameters,
and equivalence with a direct run. Only 127.0.0.1 and the fake model; nothing here calls a real model."""

import json
import re
import threading

import pytest
from fastapi.testclient import TestClient

from fake_model import make_server
from maef_api.adapters.base import Message, ModelResponse, ToolCall, ToolSpec
from maef_api.adapters.http import ModelHTTPError
from maef_api.adapters.openai_compatible import OpenAICompatibleAdapter
from maef_api.credentials import Credentials
from maef_api.guard import BudgetGuard
from maef_api.harness import LedgerSink, PreparedRun, execute
from maef_api.ledger import Ledger
from maef_api.model_call import ModelAccountant
from maef_api.models import Budget, ModelSettings
from maef_api.proxy import ProxyRegistry, make_proxy_app, proxy_client, serve_proxy
from maef_api.tools import ToolResult
from test_http_adapters import make_profile
from test_run_execution import definition

BAD_KEY = "not-the-key"
TOOL_RESPONSE = ModelResponse(
    text="",
    tool_calls=(ToolCall("call_a", "lookup", {"key": "k1"}),),
    stop_reason="tool_use",
    input_tokens=100,
    output_tokens=20,
    cache_read_tokens=10,
    reasoning_tokens=5,
    model="m-served",
    response_id="gen-1",
)
TEXT_RESPONSE = ModelResponse(
    text="Hello there.", tool_calls=(), stop_reason="end_turn", input_tokens=50, output_tokens=7
)


class Recorder:
    """An adapter that records its calls and answers from a script (the last step repeats); an exception is raised."""

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), []

    def converse(self, **kw):
        self.calls.append(kw)
        step = self.steps[min(len(self.calls), len(self.steps)) - 1]
        if isinstance(step, Exception):
            raise step
        return step


class Lookup:
    def specs(self):
        return [ToolSpec("lookup", "Look a key up.", {"type": "object"})]

    def invoke(self, name, arguments):
        return ToolResult("RESULT-TEXT", False)


@pytest.fixture
def store(tmp_path):
    s = Ledger(tmp_path / "proxy.db")
    s.ensure_account("default", 5_000_000)
    return s


def pinned(base_url="http://127.0.0.1:9/v1", model=None):
    d = definition()
    update = {"profile": make_profile("openai-compatible", base_url)}
    if model is not None:
        update["agent"] = d.agent.model_copy(update={"runtime": d.agent.runtime.model_copy(update={"model": model})})
    return d.model_copy(update=update)


class Rig:
    """A session attached to an accountant over a real ledger run, served through an in-process ASGI client."""

    def __init__(self, store, adapter, *, reserved=200_000, max_turns=5, cancelled=None, d=None):
        self.d = d or pinned()
        self.budget = Budget(max_tokens=200_000, max_turns=max_turns)
        self.run_id = store.admit(self.d, self.budget, prompt_bytes=1000, instruction="Q?")
        self.sink = LedgerSink(store, self.run_id)
        self.store, self.adapter = store, adapter
        profile = self.d.profile
        guard = BudgetGuard(self.budget, reserved, profile.max_output_tokens, cancelled=cancelled)
        self.acct = ModelAccountant(self.sink, profile, self.d.agent.runtime.model, guard, profile.max_output_tokens)
        self.registry = ProxyRegistry()
        self.session = self.registry.open(self.run_id, adapter)
        self.session.attach(self.acct)
        self.http = TestClient(make_proxy_app(self.registry))
        self.headers = {"Authorization": f"Bearer {self.session.key}"}

    def post(self, body, headers=None):
        return self.http.post("/v1/chat/completions", json=body, headers=headers or self.headers)

    def events(self, type=None):
        events = self.store.get(self.run_id).events
        return [e.payload for e in events if type is None or e.type == type]


def hello(**extra):
    return {
        "model": "anything",
        "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}],
        **extra,
    }


# --- OpenAI-shaped answers ---


def test_proxy_non_streaming_response_is_openai_shaped(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    reply = rig.post(hello())
    assert reply.status_code == 200
    body = reply.json()
    assert body["object"] == "chat.completion" and body["model"] == "m-1"
    (choice,) = body["choices"]
    assert choice["message"] == {"role": "assistant", "content": "Hello there."}
    assert choice["finish_reason"] == "stop"
    assert body["usage"]["prompt_tokens"] == 50 and body["usage"]["completion_tokens"] == 7
    assert body["usage"]["total_tokens"] == 57
    call = rig.adapter.calls[0]
    assert call["system"] == "S" and call["messages"] == [Message("user", "hi")]
    models = rig.http.get("/v1/models", headers=rig.headers).json()
    assert [m["id"] for m in models["data"]] == ["m-1"]


def parse_sse(text):
    lines = [ln for ln in text.split("\n\n") if ln]
    assert lines[-1] == "data: [DONE]"
    return [json.loads(ln.removeprefix("data: ")) for ln in lines[:-1]]


def test_proxy_streaming_reassembles_content_tool_calls_and_usage(store):
    rig = Rig(store, Recorder(ModelResponse("Thinking out loud", TOOL_RESPONSE.tool_calls, "tool_use", 100, 20)))
    reply = rig.post(hello(stream=True))
    assert reply.headers["content-type"].startswith("text/event-stream")
    chunks = parse_sse(reply.text)
    assert {c["object"] for c in chunks} == {"chat.completion.chunk"}
    content, calls = "", {}
    for c in chunks:
        delta = c["choices"][0]["delta"]
        content += delta.get("content") or ""
        for t in delta.get("tool_calls", []):
            entry = calls.setdefault(t["index"], {"id": t["id"], "name": "", "arguments": ""})
            entry["name"] += t["function"]["name"]
            entry["arguments"] += t["function"]["arguments"]
    assert content == "Thinking out loud"
    assert [(c["id"], c["name"], json.loads(c["arguments"])) for c in calls.values()] == [
        ("call_a", "lookup", {"key": "k1"})
    ]
    final = chunks[-1]
    assert final["choices"][0]["finish_reason"] == "tool_calls"
    assert final["usage"]["prompt_tokens"] == 100 and final["usage"]["total_tokens"] == 120
    assert all("usage" not in c for c in chunks[:-1])


def test_proxy_tool_call_round_trip(store):
    rig = Rig(store, Recorder(TOOL_RESPONSE))
    body = hello()
    body["messages"] += [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_0", "type": "function", "function": {"name": "lookup", "arguments": '{"key": "k0"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "RESULT"},
    ]
    body["tools"] = [
        {"type": "function", "function": {"name": "lookup", "description": "Look.", "parameters": {"type": "object"}}}
    ]
    reply = rig.post(body)
    call = rig.adapter.calls[0]
    assert call["messages"] == [
        Message("user", "hi"),
        Message("assistant", "", (ToolCall("call_0", "lookup", {"key": "k0"}),)),
        Message("tool", "RESULT", tool_call_id="call_0"),
    ]
    assert call["tools"] == [ToolSpec("lookup", "Look.", {"type": "object"})]
    message = reply.json()["choices"][0]["message"]
    assert message["content"] is None and reply.json()["choices"][0]["finish_reason"] == "tool_calls"
    (tc,) = message["tool_calls"]
    assert tc["id"] == "call_a" and tc["type"] == "function"
    assert tc["function"] == {"name": "lookup", "arguments": '{"key": "k1"}'}


# --- auth ---


def test_proxy_refuses_missing_wrong_and_revoked_keys_without_calling_the_adapter(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    for headers in ({}, {"Authorization": f"Bearer {BAD_KEY}"}, {"Authorization": "Basic abc"}):
        reply = rig.http.post("/v1/chat/completions", json=hello(), headers=headers)
        assert reply.status_code == 401
        assert reply.json()["error"]["code"] == "invalid_api_key"
        assert rig.http.get("/v1/models", headers=headers).status_code == 401
    assert rig.post(hello()).status_code == 200
    rig.session.detach()  # the run ended
    assert rig.post(hello()).status_code == 401
    assert len(rig.adapter.calls) == 1
    assert rig.session.key not in json.dumps(rig.events())
    assert len(rig.session.key) >= 43  # 32 random bytes, urlsafe


# --- budget and cancel ---


def test_proxy_over_reservation_is_429_with_a_refusal_event_and_no_adapter_call(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE), reserved=100)
    reply = rig.post(hello())
    assert reply.status_code == 429
    error = reply.json()["error"]
    assert error["code"] == "budget_exhausted" and error["type"] == "insufficient_quota"
    assert rig.adapter.calls == []
    assert rig.events("model.refused") == [{"turn": 1, "code": "budget_exhausted", "stop": "tokens_exhausted"}]
    assert rig.events("model.request") == []


def test_proxy_call_after_the_budget_is_spent_is_429(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE), max_turns=1)
    assert rig.post(hello()).status_code == 200
    reply = rig.post(hello())
    assert reply.status_code == 429 and reply.json()["error"]["type"] == "rate_limit_exceeded"
    assert len(rig.adapter.calls) == 1
    assert rig.events("model.refused")[0]["stop"] == "turns_exhausted"


def test_proxy_call_after_cancel_is_403(store):
    flag = {"cancel": False}
    rig = Rig(store, Recorder(TEXT_RESPONSE), cancelled=lambda: flag["cancel"])
    assert rig.post(hello()).status_code == 200
    flag["cancel"] = True
    reply = rig.post(hello())
    assert reply.status_code == 403 and reply.json()["error"]["code"] == "run_not_active"
    assert len(rig.adapter.calls) == 1
    assert rig.events("model.refused")[0]["code"] == "run_not_active"


# --- client parameters ---


def test_proxy_ignores_client_sampling_params_and_records_them(store):
    server = make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        d = pinned(f"http://127.0.0.1:{server.server_address[1]}/v1", ModelSettings(temperature=0.2))
        upstream = OpenAICompatibleAdapter(d.profile, Credentials({}))
        rig = Rig(store, upstream, d=d)
        reply = rig.post(hello(temperature=0.9, top_p=0.5, seed=7, reasoning_effort="high", tool_choice="auto"))
        assert reply.status_code == 200
        sent = server.requests[0]
        assert sent["temperature"] == 0.2 and "top_p" not in sent and "seed" not in sent
        assert "reasoning_effort" not in sent
        (request,) = rig.events("model.request")
        assert request["client_params_ignored"] == ["reasoning_effort", "seed", "temperature", "top_p"]
    finally:
        server.shutdown()
        server.server_close()


def test_proxy_client_max_tokens_may_narrow_but_not_widen(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    cap = rig.d.profile.max_output_tokens
    rig.post(hello(max_tokens=50))
    rig.post(hello(max_completion_tokens=cap * 10))
    rig.post(hello())
    assert [c["max_output_tokens"] for c in rig.adapter.calls] == [50, cap, cap]
    assert [e["max_output_tokens"] for e in rig.events("model.request")] == [50, cap, cap]
    assert rig.events("model.request")[0].get("client_params_ignored") is None


def test_proxy_rejects_a_malformed_request_before_any_accounting(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    assert rig.post({"messages": []}).status_code == 400
    assert rig.post({"messages": [{"role": "wizard", "content": "x"}]}).status_code == 400
    assert rig.http.post("/v1/chat/completions", content=b"{", headers=rig.headers).status_code == 400
    assert rig.adapter.calls == [] and rig.events("model.request") == []


# --- adapter errors ---


def test_proxy_adapter_error_is_a_502_and_a_model_error_event(store):
    rig = Rig(store, Recorder(ModelHTTPError(500, "http_error", "SECRET-PROMPT-ECHO")))
    reply = rig.post(hello())
    assert reply.status_code == 502
    assert reply.json()["error"]["code"] == "provider_error"
    assert "SECRET-PROMPT-ECHO" not in reply.text
    assert rig.events("model.error") == [{"turn": 1, "code": "model_error:ModelHTTPError:http_500"}]
    assert rig.acct.ended == ("failed", "provider_error")


# --- equivalence with a direct run ---

# `size`/`bytes` of the transcript artifact vary with the digit count of volatile values inside it (ids, latencies); the
# transcript contents themselves are compared after normalising.
VOLATILE = {
    "latency_ms",
    "duration_ms",
    "response_id",
    "digest",
    "artifact_digest",
    "run_id",
    "t",
    "ts",
    "seq",
    "id",
    "size",
    "bytes",
}


def normal(value):
    if isinstance(value, dict):
        return {k: normal(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [normal(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"fake-\d+|#\d+", "N", value)
    return value


def run_once(store, d, adapter, *, via=None):
    budget = Budget(max_tokens=200_000, max_turns=5)
    run_id = store.admit(d, budget, prompt_bytes=1000, instruction="Q?")
    run = PreparedRun(run_id, d, budget, store.get(run_id).reserved_tokens, "Q?", Lookup(), record_transcript=True)
    sink = LedgerSink(store, run_id)
    if via is None:
        execute(sink, run, adapter)
    else:
        registry, upstream, base_url = via
        session = registry.open(run_id, upstream)
        execute(sink, run, proxy_client(d.profile, session, base_url), via_proxy=session)
    detail = store.get(run_id)
    ref = next(a for a in store.artifacts(run_id) if a.name == "transcript.jsonl")
    transcript = [json.loads(line) for line in sink.artifacts.read(ref).decode().splitlines()]
    return detail, transcript


def test_proxy_golden_equivalence_with_a_direct_run(store):
    fake = make_server(0)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    registry = ProxyRegistry()
    proxy = serve_proxy(make_proxy_app(registry), "127.0.0.1", 0)
    try:
        d = pinned(f"http://127.0.0.1:{fake.server_address[1]}/v1", ModelSettings(temperature=0.3, seed=11))
        direct, direct_transcript = run_once(store, d, OpenAICompatibleAdapter(d.profile, Credentials({})))
        upstream_direct, fake.requests = list(fake.requests), []
        via = (registry, OpenAICompatibleAdapter(d.profile, Credentials({})), proxy.base_url)
        proxied, proxied_transcript = run_once(store, d, None, via=via)

        assert direct.status == proxied.status == "succeeded"
        assert direct.tokens_used == proxied.tokens_used == 310
        assert [e.type for e in direct.events] == [e.type for e in proxied.events]
        assert [normal(e.payload) for e in direct.events] == [normal(e.payload) for e in proxied.events]
        assert normal(direct_transcript) == normal(proxied_transcript)
        assert [r["type"] for r in direct_transcript] == ["system", "user", "assistant", "tool", "assistant", "end"]
        assert len(upstream_direct) == len(fake.requests) == 2
        assert upstream_direct == fake.requests  # the upstream saw the same bodies, so the factor under test held
        assert fake.requests[0]["temperature"] == 0.3 and fake.requests[0]["seed"] == 11
        assert not any(e.type == "model.refused" for e in proxied.events)
        assert registry.find("anything") is None and not registry._sessions  # the key was revoked at run end
    finally:
        proxy.stop()
        fake.shutdown()
        fake.server_close()


def test_proxy_serve_requires_an_explicit_host():
    with pytest.raises(TypeError):
        serve_proxy(make_proxy_app(ProxyRegistry()))  # ty: ignore[missing-argument]


def test_proxy_over_budget_ends_a_proxied_run_like_a_direct_one(store):
    fake = make_server(0)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    registry = ProxyRegistry()
    proxy = serve_proxy(make_proxy_app(registry), "127.0.0.1", 0)
    try:
        d = pinned(f"http://127.0.0.1:{fake.server_address[1]}/v1")
        budget = Budget(max_tokens=200_000, max_turns=1)
        run_id = store.admit(d, budget, prompt_bytes=1000, instruction="Q?")
        run = PreparedRun(run_id, d, budget, store.get(run_id).reserved_tokens, "Q?", Lookup())
        session = registry.open(run_id, OpenAICompatibleAdapter(d.profile, Credentials({})))
        execute(LedgerSink(store, run_id), run, proxy_client(d.profile, session, proxy.base_url), via_proxy=session)
        detail = store.get(run_id)
        assert (detail.status, detail.terminal_reason) == ("failed", "turns_exhausted")
        assert len(fake.requests) == 1
        assert [e.type for e in detail.events].count("model.refused") == 1
    finally:
        proxy.stop()
        fake.shutdown()
        fake.server_close()


def test_proxy_refuses_an_oversized_declared_body_before_reading_it():
    from types import SimpleNamespace

    from starlette.testclient import TestClient

    from maef_api.proxy import MAX_BODY_BYTES, ProxyRegistry, make_proxy_app

    registry = ProxyRegistry()
    session = registry.open("r-big", upstream=None)  # type: ignore[arg-type]
    session._acct = SimpleNamespace()  # type: ignore[assignment]  # active, so auth passes; the body is never read
    client = TestClient(make_proxy_app(registry))
    headers = {"authorization": f"Bearer {session.key}", "content-length": str(MAX_BODY_BYTES + 1)}
    r = client.post("/v1/chat/completions", content=b"{}", headers=headers)
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"


# --- Anthropic Messages-shaped answers ---


def message_request(**extra):
    return {
        "model": "anything",
        "max_tokens": 1024,
        "system": "S",
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }


def test_messages_non_streaming_response_is_anthropic_shaped(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    reply = rig.http.post("/v1/messages", json=message_request(), headers=rig.headers)
    assert reply.status_code == 200
    body = reply.json()
    assert body["type"] == "message" and body["role"] == "assistant"
    assert body["content"] == [{"type": "text", "text": "Hello there."}]
    assert body["stop_reason"] == "end_turn" and body["stop_sequence"] is None
    assert body["usage"]["input_tokens"] == 50 and body["usage"]["output_tokens"] == 7
    call = rig.adapter.calls[0]
    assert call["system"] == "S" and call["messages"] == [Message("user", "hi")]


def test_messages_tool_use_round_trip(store):
    rig = Rig(store, Recorder(TOOL_RESPONSE))
    body = message_request(
        tools=[{"name": "lookup", "description": "Look a key up.", "input_schema": {"type": "object"}}]
    )
    body["messages"] += [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "checking"},
                {"type": "tool_use", "id": "call_a", "name": "lookup", "input": {"key": "k1"}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_a", "content": "RESULT-TEXT"}]},
    ]
    reply = rig.http.post("/v1/messages", json=body, headers=rig.headers)
    assert reply.status_code == 200
    assert reply.json()["content"] == [{"type": "tool_use", "id": "call_a", "name": "lookup", "input": {"key": "k1"}}]
    assert reply.json()["stop_reason"] == "tool_use"
    call = rig.adapter.calls[0]
    assert call["messages"] == [
        Message("user", "hi"),
        Message("assistant", "checking", (ToolCall("call_a", "lookup", {"key": "k1"}),)),
        Message("tool", "RESULT-TEXT", tool_call_id="call_a"),
    ]
    assert call["tools"] == [ToolSpec("lookup", "Look a key up.", {"type": "object"})]


def test_messages_streaming_event_sequence(store):
    rig = Rig(store, Recorder(TOOL_RESPONSE))
    reply = rig.http.post("/v1/messages", json=message_request(stream=True), headers=rig.headers)
    assert reply.headers["content-type"].startswith("text/event-stream")
    frames = [f for f in reply.text.split("\n\n") if f]
    kinds = [f.splitlines()[0].removeprefix("event: ") for f in frames]
    assert kinds[0] == "message_start" and kinds[-1] == "message_stop"
    assert kinds.count("content_block_start") == kinds.count("content_block_stop")
    data = [json.loads(next(line for line in f.splitlines() if line.startswith("data: "))[6:]) for f in frames]
    assert data[0]["message"]["usage"]["input_tokens"] == 100
    assert data[-2]["delta"]["stop_reason"] == "tool_use" and data[-2]["usage"]["output_tokens"] == 20
    delta = next(d for d in data if d["type"] == "content_block_delta" and d["delta"]["type"] == "input_json_delta")
    assert json.loads(delta["delta"]["partial_json"]) == {"key": "k1"}


def test_messages_x_api_key_auth_and_ignored_parameters(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    headers = {"x-api-key": rig.session.key, "anthropic-version": "2023-06-01"}
    reply = rig.http.post("/v1/messages", json=message_request(temperature=0.2), headers=headers)
    assert reply.status_code == 200
    assert rig.events("model.request")[0]["client_params_ignored"] == ["temperature"]
    refused = rig.http.post("/v1/messages", json=message_request(), headers={"x-api-key": BAD_KEY})
    assert refused.status_code == 401 and refused.json()["type"] == "error"


def test_messages_system_role_in_the_list_joins_the_system_prompt(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    body = message_request()
    body["messages"] = [{"role": "system", "content": "extra rules"}, *body["messages"]]
    assert rig.http.post("/v1/messages", json=body, headers=rig.headers).status_code == 200
    assert rig.adapter.calls[0]["system"] == "S\n\nextra rules"


def test_messages_bad_request_is_anthropic_shaped_and_count_tokens_estimates(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    reply = rig.http.post(
        "/v1/messages", json={"model": "x", "messages": [{"role": "user", "content": "hi"}]}, headers=rig.headers
    )
    assert reply.status_code == 400
    assert reply.json()["type"] == "error" and "max_tokens" in reply.json()["error"]["message"]
    count = rig.http.post(
        "/v1/messages/count_tokens", json={"messages": [{"role": "user", "content": "hi"}]}, headers=rig.headers
    )
    assert count.status_code == 200 and count.json()["input_tokens"] >= 1
