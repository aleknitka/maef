"""Served-model capture (maef#426): what each adapter reports, the model.response event and transcript fields,
the run-level consistency on settle (both backends), the v15 -> v16 migration and the report by arm."""

# ruff: noqa: F811  (the `fake` fixture is imported)
import json
import sqlite3
import threading

import pytest
import yaml

from fake_model import make_server
from maef_api.adapters.anthropic import AnthropicAdapter
from maef_api.adapters.base import Message, ModelResponse, ToolCall
from maef_api.adapters.bedrock import BedrockAdapter
from maef_api.adapters.openai_compatible import OpenAICompatibleAdapter
from maef_api.harness import LedgerSink, PreparedRun, execute
from maef_api.ledger import MIGRATIONS, Ledger, _split
from maef_api.models import Budget, ModelEndpointProfile, ServedModel
from maef_api.served import served_summary
from test_experiment_report import build, build_experiment
from test_http_adapters import OPENAI_OK, fake, make_profile  # noqa: F401  (fake is a fixture)
from test_run_execution import definition
from test_transcript import Lookup, Scripted, transcript

MSG = [Message("user", "hi")]
KW = dict(system="s", messages=MSG, tools=[], max_output_tokens=10, timeout_seconds=5)


def served(model_id=None, provider=None, fp=None, route=None):
    return ServedModel(model_id=model_id, provider=provider, system_fingerprint=fp, route=route)


# --- the model ---


def test_served_model_rejects_unknown_fields_and_lists_only_what_was_reported():
    with pytest.raises(ValueError):
        ServedModel.model_validate({"model_id": "m", "region": "x"})
    assert ServedModel().reported() == {}
    assert served("m", fp="fp").reported() == {"model_id": "m", "system_fingerprint": "fp"}


# --- adapters ---


def test_served_openai_compatible_parses_model_provider_and_fingerprint(fake):
    body = {**OPENAI_OK, "model": "gpt-x-2026", "provider": "Parasail", "system_fingerprint": "fp_123"}
    f = fake([(200, body)])
    r = OpenAICompatibleAdapter(make_profile("openai-compatible", f.url + "/v1"), _creds()).converse(**KW)
    assert r.served == served("gpt-x-2026", "Parasail", "fp_123")  # route is never invented


def test_served_openai_compatible_leaves_absent_fields_none(fake):
    f = fake([(200, OPENAI_OK), (200, {**OPENAI_OK, "model": "llama3:8b", "system_fingerprint": 7})])
    adapter = OpenAICompatibleAdapter(make_profile("openai-compatible", f.url + "/v1"), _creds())
    assert adapter.converse(**KW).served == ServedModel()  # no model in the body: not copied from the request
    assert adapter.converse(**KW).served == served("llama3:8b")  # a non-string fingerprint is ignored; Ollama shape


def test_served_anthropic_reports_the_model_of_the_reply_only(fake):
    base = {
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 1},
    }
    f = fake([(200, {**base, "model": "claude-served-1"}), (200, base)])
    adapter = AnthropicAdapter(make_profile("anthropic", f.url, cred="env:KEY"), _creds("env:KEY"))
    assert adapter.converse(**KW).served == served("claude-served-1")
    assert adapter.converse(**KW).served == ServedModel()


class BedrockClient:
    def converse(self, **kw):
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 3, "outputTokens": 1},
            "ResponseMetadata": {"RequestId": "r-1", "HTTPHeaders": {"x-amzn-requestid": "r-1"}},
        }


def test_served_bedrock_reports_nothing_because_converse_only_echoes_the_requested_id():
    profile = ModelEndpointProfile.model_validate(
        yaml.safe_load("""
schema_version: maef.dev/v1alpha1
id: p-bed
version: 0.1.0
display_name: T
vendor: T
api_dialect: bedrock-converse
endpoint: {kind: amazon-bedrock, region: eu-north-1, model_id: global.test.model-1, routing: global}
credential_ref: aws:default-chain
""")
    )
    response = BedrockAdapter(profile, client=BedrockClient()).converse(**KW)
    assert response.served == ServedModel()  # model_id None: the requested id is not "served"


def _creds(ref="none:local"):
    from maef_api.credentials import Credentials

    return Credentials({"KEY": "k"}) if ref == "env:KEY" else Credentials({})


# --- the consistency rule ---


def tup(model_id=None, provider=None, system_fingerprint=None):
    return {"model_id": model_id, "provider": provider, "system_fingerprint": system_fingerprint}


def test_served_summary_nothing_reported_is_unknown():
    assert served_summary([]) == (None, None)
    assert served_summary([tup(), tup()]) == (None, None)


def test_served_summary_same_values_are_consistent_with_counts():
    consistent, values = served_summary([tup("m", "P", "f")] * 3)
    assert consistent is True
    assert values == [{"model_id": "m", "provider": "P", "system_fingerprint": "f", "count": 3}]


def test_served_summary_a_changed_provider_or_fingerprint_is_inconsistent_and_lists_both():
    for field, a, b in (("provider", "P1", "P2"), ("system_fingerprint", "f1", "f2"), ("model_id", "m1", "m2")):
        first, second = {**tup("m", "P", "f"), field: a}, {**tup("m", "P", "f"), field: b}
        consistent, values = served_summary([first, second, first])
        assert consistent is False
        assert [(v[field], v["count"]) for v in values] == [(a, 2), (b, 1)]


def test_served_summary_partial_reporting_missing_field_is_never_a_disagreement():
    # a fingerprint on turn 1 only: not comparable, so no disagreement
    assert served_summary([tup("m", "P", "f"), tup("m", "P", None)])[0] is True
    # ...but a disagreement on a field every turn reported still counts
    assert served_summary([tup("m", "P", "f"), tup("m", "Q", None)])[0] is False
    # a turn that reported nothing at all does not take part
    consistent, values = served_summary([tup("m", None, "f"), tup(), tup("m", None, "f")])
    assert consistent is True and values[0]["count"] == 2


# --- harness: events, transcript, run record ---


def turn(served_model, *, tool=False):
    return ModelResponse(
        text="" if tool else "done",
        tool_calls=(ToolCall("c1", "lookup", {"key": "k"}),) if tool else (),
        stop_reason="tool_use" if tool else "end_turn",
        input_tokens=10,
        output_tokens=5,
        served=served_model,
    )


@pytest.fixture
def store(ledger_target):
    s = Ledger(ledger_target("served.db"))
    s.ensure_account("default", 5_000_000)
    return s


def run_turns(store, first, second, *, record=False):
    d = definition()
    budget = Budget(max_tokens=200_000, max_turns=5)
    run_id = store.admit(d, budget, prompt_bytes=1000, instruction="Q?")
    run = PreparedRun(run_id, d, budget, store.get(run_id).reserved_tokens, "Q?", Lookup(), record_transcript=record)
    sink = LedgerSink(store, run_id)
    execute(sink, run, Scripted(turn(first, tool=True), turn(second)))
    return store.get(run_id), sink


def event_served(run):
    return [e.payload.get("served", "absent") for e in run.events if e.type == "model.response"]


def test_served_event_payload_carries_all_four_keys_and_is_omitted_when_nothing_reported(store):
    run, _ = run_turns(store, served("m", "P", "f"), ServedModel())
    assert event_served(run) == [
        {"model_id": "m", "provider": "P", "system_fingerprint": "f", "route": None},
        "absent",
    ]
    run, _ = run_turns(store, ServedModel(), None)
    assert event_served(run) == ["absent", "absent"]


def test_served_transcript_turn_carries_served_and_omits_it_when_unreported(store):
    run, sink = run_turns(store, served("m", fp="f", route="r1"), ServedModel(), record=True)
    first, second = [r for r in transcript(store, sink, run.id) if r["type"] == "assistant"]
    assert first["served"] == {"model_id": "m", "provider": None, "system_fingerprint": "f", "route": "r1"}
    assert "served" not in second


def test_served_run_record_is_true_false_or_null(store):
    same, _ = run_turns(store, served("m", "P", "f"), served("m", "P", "f"))
    assert same.served_consistent is True
    assert same.served_values == [{"model_id": "m", "provider": "P", "system_fingerprint": "f", "count": 2}]

    switched, _ = run_turns(store, served("m", "P1", "f"), served("m", "P2", "f"))
    assert switched.served_consistent is False
    assert {v["provider"] for v in switched.served_values} == {"P1", "P2"}
    changed, _ = run_turns(store, served("m", "P", "f1"), served("m", "P", "f2"))
    assert changed.served_consistent is False and len(changed.served_values) == 2

    nothing, _ = run_turns(store, ServedModel(), ServedModel())
    assert (nothing.served_consistent, nothing.served_values) == (None, None)
    assert store.get(nothing.id).served_consistent is None


def test_served_partial_fingerprint_reporting_is_consistent_in_the_ledger(store):
    run, _ = run_turns(store, served("m", "P", "f"), served("m", "P", None))
    assert run.served_consistent is True
    assert sum(v["count"] for v in run.served_values) == 2


# --- the fake model over HTTP ---


def converse_through_fake(served_config):
    server = make_server(0, served=served_config)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        profile = make_profile("openai-compatible", f"http://127.0.0.1:{server.server_address[1]}/v1")
        adapter = OpenAICompatibleAdapter(profile, _creds())
        first = adapter.converse(**KW)
        second = adapter.converse(
            system="s",
            messages=[
                *MSG,
                Message("assistant", "", (ToolCall("c", "t", {}),)),
                Message("tool", "r", tool_call_id="c"),
            ],
            tools=[],
            max_output_tokens=10,
            timeout_seconds=5,
        )
    finally:
        server.shutdown()
        server.server_close()
    return first.served, second.served


def test_served_fake_model_switches_provider_or_fingerprint_between_turns():
    one, two = converse_through_fake(
        [
            {"model": "m-1", "provider": "Alpha", "system_fingerprint": "fp-1"},
            {"model": "m-1", "provider": "Beta", "system_fingerprint": "fp-2"},
        ]
    )
    assert (one.provider, one.system_fingerprint) == ("Alpha", "fp-1")
    assert (two.provider, two.system_fingerprint) == ("Beta", "fp-2")
    consistent, values = served_summary([one.model_dump(), two.model_dump()])
    assert consistent is False and len(values) == 2

    fixed = converse_through_fake({"model": "m-1", "provider": "Alpha"})
    assert served_summary([s.model_dump() for s in fixed])[0] is True
    none = converse_through_fake({"model": None})
    assert served_summary([s.model_dump() for s in none]) == (None, None)


# --- migrations ---


def test_served_columns_exist_after_migrating_a_v15_sqlite_database(tmp_path):
    path = tmp_path / "v15.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(MIGRATIONS[:15], start=1):
        for statement in _split(script):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version={n}")
    conn.close()
    store = Ledger(path)
    with sqlite3.connect(path) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert {"served_consistent", "served_values"} <= {r[1] for r in check.execute("PRAGMA table_info(runs)")}
    store.ensure_account("default", 1_000_000)
    run, _ = run_turns(store, served("m"), served("m"))
    assert run.served_consistent is True


def test_served_migration_adds_the_columns_on_both_backends(store):
    run, _ = run_turns(store, served("m"), served("n"))
    (listed,) = [r for r in store.list() if r.id == run.id]
    assert listed.served_consistent is False and json.dumps(listed.served_values)


# --- the report ---


def served_by_arm(arm, seed, noise, repeat):
    if arm == "a":
        return [{"model_id": "m", "provider": "P", "system_fingerprint": "f", "route": None}] * 2
    if (seed, noise, repeat) == (1, 0, 1):
        return [
            {"model_id": "m", "provider": "P", "system_fingerprint": "f1", "route": None},
            {"model_id": "m", "provider": "P", "system_fingerprint": "f2", "route": None},
        ]
    return None  # arm b's other runs reported nothing


def test_served_report_by_arm_counts_runs_and_warns_on_inconsistency(store):
    exp = build_experiment(store, served=served_by_arm)
    report = build(store, exp)
    sm = report.served_model
    assert sm.status == "recorded"
    a, b = sm.by_arm["a"], sm.by_arm["b"]
    assert (a.consistent_runs, a.inconsistent_runs, a.unreported_runs) == (16, 0, 0)
    assert (b.consistent_runs, b.inconsistent_runs, b.unreported_runs) == (0, 1, 15)
    assert [(v.system_fingerprint, v.count) for v in b.values] == [("f1", 1), ("f2", 1)]
    assert any(w.startswith("arm b:") and "served_model" in w for w in report.warnings)
    from maef_api.experiments import report as rep

    assert "| Served model | inconsistent in arm b |" in rep.render_markdown(report)


def test_served_report_without_any_reported_value_says_not_reported(store):
    from maef_api.experiments import report as rep

    report = build(store, build_experiment(store))
    assert report.served_model.status == "not_reported"
    assert all(a.unreported_runs == 16 for a in report.served_model.by_arm.values())
    assert not any("served" in w for w in report.warnings)
    assert "| Served model | not reported |" in rep.render_markdown(report)


def test_served_report_warns_when_an_arm_used_several_models_or_providers(store):
    def several(arm, seed, noise, repeat):
        provider = "P1" if seed < 3 else "P2"
        model = "m-1" if seed < 3 else "m-2"
        return [{"model_id": model, "provider": provider, "system_fingerprint": None, "route": None}]

    report = build(store, build_experiment(store, served=several))
    assert "arm a was served by 2 different models; see served_model" in report.warnings
    assert "arm b was served by 2 different providers; see served_model" in report.warnings
    assert all(a.inconsistent_runs == 0 for a in report.served_model.by_arm.values())
