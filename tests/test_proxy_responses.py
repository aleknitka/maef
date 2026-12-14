"""The Responses endpoint of the model proxy (maef#513): shapes, streaming events, round trips, refusals, and
parity with /v1/chat/completions. Fake model only."""

import json

import pytest

from maef_api.adapters.base import Message, ModelResponse, ToolCall, ToolSpec
from maef_api.adapters.http import ModelHTTPError
from maef_api.ledger import Ledger
from test_proxy import (
    BAD_KEY,
    TEXT_RESPONSE,
    TOOL_RESPONSE,
    Recorder,
    Rig,
    hello,
    normal,
)


@pytest.fixture
def store(tmp_path):
    s = Ledger(tmp_path / "proxy.db")
    s.ensure_account("default", 5_000_000)
    return s


def rpost(rig, body, headers=None):
    return rig.http.post("/v1/responses", json=body, headers=headers or rig.headers)


def ask(**extra):
    return {"model": "anything", "instructions": "S", "input": "hi", **extra}


def sse(text):
    events = []
    for block in text.split("\n\n"):
        if block:
            head, data = block.split("\n")
            payload = json.loads(data.removeprefix("data: "))
            assert head == f"event: {payload['type']}"
            events.append(payload)
    return events


def test_responses_text_reply_shape(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    reply = rpost(rig, ask())
    assert reply.status_code == 200
    body = reply.json()
    assert body["object"] == "response" and body["status"] == "completed" and body["model"] == "m-1"
    assert body["id"].startswith("resp_")
    (msg,) = body["output"]
    assert msg["type"] == "message" and msg["role"] == "assistant" and msg["id"].startswith("msg_")
    assert msg["content"] == [{"type": "output_text", "text": "Hello there.", "annotations": []}]
    call = rig.adapter.calls[0]
    assert call["system"] == "S" and call["messages"] == [Message("user", "hi")]


def test_responses_tool_call_reply_and_usage_match_the_accountant(store):
    rig = Rig(store, Recorder(TOOL_RESPONSE))
    body = rpost(rig, ask()).json()
    assert body["id"] == "gen-1" and body["model"] == "m-served"
    (item,) = body["output"]
    assert item["type"] == "function_call" and item["id"].startswith("fc_")
    assert (item["call_id"], item["name"], json.loads(item["arguments"])) == ("call_a", "lookup", {"key": "k1"})
    assert body["usage"] == {
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 120,
        "input_tokens_details": {"cached_tokens": 10},
        "output_tokens_details": {"reasoning_tokens": 5},
    }
    (usage,) = rig.events("usage.recorded")
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 20


def test_responses_length_stop_is_incomplete(store):
    rig = Rig(store, Recorder(ModelResponse("cut", (), "max_tokens", 5, 5)))
    body = rpost(rig, ask()).json()
    assert body["status"] == "incomplete" and body["incomplete_details"] == {"reason": "max_output_tokens"}


def test_responses_round_trip_items_reach_the_adapter_as_messages(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    body = ask(
        input=[
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "D"}]},
            {"role": "user", "content": "hi"},
            {"type": "reasoning", "id": "rs_1", "summary": []},
            {"type": "function_call", "call_id": "call_0", "name": "lookup", "arguments": '{"key": "k0"}'},
            {"type": "function_call_output", "call_id": "call_0", "output": "RESULT"},
        ],
        tools=[{"type": "function", "name": "lookup", "description": "Look.", "parameters": {"type": "object"}}],
        temperature=0.9,
        store=False,
    )
    assert rpost(rig, body).status_code == 200
    call = rig.adapter.calls[0]
    assert call["system"] == "S\n\nD"
    assert call["messages"] == [
        Message("user", "hi"),
        Message("assistant", "", (ToolCall("call_0", "lookup", {"key": "k0"}),)),
        Message("tool", "RESULT", tool_call_id="call_0"),
    ]
    assert call["tools"] == [ToolSpec("lookup", "Look.", {"type": "object"})]
    (request,) = rig.events("model.request")
    assert request["client_params_ignored"] == ["input.reasoning", "store", "temperature"]


def test_responses_streaming_event_sequence(store):
    rig = Rig(store, Recorder(ModelResponse("Thinking out loud", TOOL_RESPONSE.tool_calls, "tool_use", 100, 20)))
    reply = rpost(rig, ask(stream=True))
    assert reply.headers["content-type"].startswith("text/event-stream")
    events = sse(reply.text)
    types = [e["type"] for e in events]
    assert types == [
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.output_item.done",
        "response.output_item.added",
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
        "response.output_item.done",
        "response.completed",
    ]
    seqs = [e["sequence_number"] for e in events]
    assert seqs == sorted(set(seqs))
    text = "".join(e["delta"] for e in events if e["type"] == "response.output_text.delta")
    args = "".join(e["delta"] for e in events if e["type"] == "response.function_call_arguments.delta")
    assert text == "Thinking out loud" and json.loads(args) == {"key": "k1"}
    final = events[-1]["response"]
    assert final["status"] == "completed" and final["usage"]["total_tokens"] == 120
    assert [i["type"] for i in final["output"]] == ["message", "function_call"]
    assert events[0]["response"]["status"] == "in_progress" and events[0]["response"]["output"] == []


def test_responses_parity_with_chat_completions(store):
    script = (TOOL_RESPONSE, TEXT_RESPONSE)
    chat, resp = Rig(store, Recorder(*script)), Rig(store, Recorder(*script))
    chat_turns = [
        hello(),
        {
            **hello(),
            "messages": hello()["messages"]
            + [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": '{"key": "k1"}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_a", "content": "R"},
            ],
        },
    ]
    for body in chat_turns:
        assert chat.post(body).status_code == 200
    resp_turns = [
        ask(),
        ask(
            input=[
                {"role": "user", "content": "hi"},
                {"type": "function_call", "call_id": "call_a", "name": "lookup", "arguments": '{"key": "k1"}'},
                {"type": "function_call_output", "call_id": "call_a", "output": "R"},
            ]
        ),
    ]
    for body in resp_turns:
        assert rpost(resp, body).status_code == 200
    strip = lambda calls: [{k: v for k, v in c.items() if k != "timeout_seconds"} for c in calls]  # noqa: E731
    assert strip(chat.adapter.calls) == strip(resp.adapter.calls)
    assert [normal(e) for e in chat.events()] == [normal(e) for e in resp.events()]
    assert chat.store.get(chat.run_id).tokens_used == resp.store.get(resp.run_id).tokens_used


def test_responses_drops_codex_namespace_and_web_search_tools_and_names_them(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    tools = [
        {"type": "function", "name": "exec_command", "parameters": {"type": "object"}},
        {"type": "namespace", "name": "goals", "tools": [{"type": "function", "name": "get_goal"}]},
        {"type": "web_search"},
    ]
    assert rpost(rig, ask(tools=tools)).status_code == 200
    assert [t.name for t in rig.adapter.calls[0]["tools"]] == ["exec_command"]
    assert rig.events("model.request")[0]["client_params_ignored"] == ["tools.namespace", "tools.web_search"]


def test_responses_refusals_and_bad_requests(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE))
    for headers in ({}, {"Authorization": f"Bearer {BAD_KEY}"}):
        reply = rig.http.post("/v1/responses", json=ask(), headers=headers)
        assert reply.status_code == 401 and reply.json()["error"]["code"] == "invalid_api_key"
    shell = rpost(rig, ask(tools=[{"type": "local_shell"}]))
    assert shell.status_code == 400 and "local_shell" in shell.json()["error"]["message"]
    for bad in (
        {"input": []},
        {"input": 5},
        {"input": [{"type": "wizard"}]},
        ask(max_output_tokens=0),
        ask(stream="y"),
    ):
        assert rpost(rig, bad).status_code == 400
    assert rig.http.post("/v1/responses", content=b"{", headers=rig.headers).status_code == 400
    assert rig.adapter.calls == [] and rig.events("model.request") == []


def test_responses_over_reservation_is_429(store):
    rig = Rig(store, Recorder(TEXT_RESPONSE), reserved=100)
    reply = rpost(rig, ask())
    assert reply.status_code == 429 and reply.json()["error"]["code"] == "budget_exhausted"
    assert rig.adapter.calls == [] and rig.events("model.refused")[0]["stop"] == "tokens_exhausted"


def test_responses_after_cancel_is_403(store):
    flag = {"cancel": False}
    rig = Rig(store, Recorder(TEXT_RESPONSE), cancelled=lambda: flag["cancel"])
    assert rpost(rig, ask()).status_code == 200
    flag["cancel"] = True
    reply = rpost(rig, ask())
    assert reply.status_code == 403 and reply.json()["error"]["code"] == "run_not_active"


def test_responses_adapter_error_is_502(store):
    rig = Rig(store, Recorder(ModelHTTPError(500, "http_error", "SECRET")))
    reply = rpost(rig, ask())
    assert reply.status_code == 502 and "SECRET" not in reply.text
    assert rig.events("model.error")


def test_responses_oversized_declared_body_is_413():
    from types import SimpleNamespace

    from starlette.testclient import TestClient

    from maef_api.proxy import MAX_BODY_BYTES, ProxyRegistry, make_proxy_app

    registry = ProxyRegistry()
    session = registry.open("r-big", upstream=None)  # type: ignore[arg-type]
    session._acct = SimpleNamespace()  # type: ignore[assignment]
    client = TestClient(make_proxy_app(registry))
    headers = {"authorization": f"Bearer {session.key}", "content-length": str(MAX_BODY_BYTES + 1)}
    r = client.post("/v1/responses", content=b"{}", headers=headers)
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"
