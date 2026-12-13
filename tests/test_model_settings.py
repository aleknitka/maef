"""Per-agent request settings (maef#2.4): request bodies per adapter, the variant merge, load and lint refusals,
run-time rejection (non-optional ends the run, optional is dropped once) and manifest stability."""

import hashlib
import json
import threading

import pytest
import yaml
from pydantic import ValidationError

from conftest import copy_research_analyst
from fake_model import make_server
from maef_api.adapters.anthropic import AnthropicAdapter
from maef_api.adapters.base import Message, ModelResponse, ToolCall
from maef_api.adapters.bedrock import BedrockAdapter
from maef_api.adapters.http import ModelHTTPError
from maef_api.adapters.openai_compatible import OpenAICompatibleAdapter
from maef_api.credentials import Credentials
from maef_api.definitions import Definitions, ResolveError
from maef_api.endings import ending_of
from maef_api.harness import LedgerSink, PreparedRun, execute
from maef_api.ledger import Ledger
from maef_api.lint import lint_repo
from maef_api.manifest import RunManifest, build_manifest, canonical_json, request_settings, verify
from maef_api.models import AgentDefinition, Budget, ModelSettings
from maef_api.registry import AgentRegistry, ModelProfileRegistry
from maef_api.variants import VariantError, apply_variant
from test_api import PROFILE
from test_http_adapters import Fake, make_profile
from test_manifest import conditions
from test_run_execution import definition
from test_transcript import Lookup, Scripted


def turn_response(*, tool=False):
    return ModelResponse(
        text="" if tool else "done",
        tool_calls=(ToolCall("c1", "lookup", {"key": "k"}),) if tool else (),
        stop_reason="tool_use" if tool else "end_turn",
        input_tokens=10,
        output_tokens=5,
    )


KW = dict(system="s", messages=[Message("user", "hi")], tools=[], max_output_tokens=300, timeout_seconds=5)
ALL = {"reasoning_effort": "low", "temperature": 0.2, "top_p": 0.9, "seed": 7, "max_output_tokens": 200}


def settings(**kw):
    return ModelSettings.model_validate(kw)


def agent_with(model=None, variants=None):
    runtime = {"model": model} if model is not None else {}
    return AgentDefinition.model_validate(
        {
            "schema_version": "maef.dev/v1alpha1",
            "id": "a-one",
            "version": "0.1.0",
            "display_name": "A",
            "description": "d",
            "runtime": runtime,
            "variants": variants or {},
        }
    )


# --- the model ---


def test_model_settings_validation():
    assert ModelSettings().extra == {} and ModelSettings().optional == []
    for bad in (
        {"temperature": -1},
        {"top_p": 0},
        {"top_p": 1.5},
        {"max_output_tokens": 0},
        {"unknown": 1},
        {"extra": {"messages": []}},
        {"extra": {"max_tokens": 5}},
        {"extra": {"provider": {}}},
        {"optional": ["nope"]},
        {"optional": ["max_output_tokens"]},
    ):
        with pytest.raises(ValidationError):
            ModelSettings.model_validate(bad)
    ModelSettings.model_validate({"extra": {"top_k": 5}, "optional": ["top_k", "seed"]})


# --- request bodies per adapter ---


def openai_body(model, **converse):
    server = make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        profile = make_profile("openai-compatible", f"http://127.0.0.1:{server.server_address[1]}/v1")
        OpenAICompatibleAdapter(profile, Credentials({})).converse(**{**KW, **converse}, settings=model)
        return server.requests[0]
    finally:
        server.shutdown()
        server.server_close()


def test_model_settings_openai_sends_only_the_set_keys():
    base = {"model", "max_tokens", "messages"}
    assert set(openai_body(None)) == base
    assert set(openai_body(settings())) == base
    body = openai_body(settings(temperature=0.2, seed=7))
    assert set(body) == base | {"temperature", "seed"} and body["temperature"] == 0.2 and body["seed"] == 7
    body = openai_body(settings(**ALL, extra={"top_k": 5, "min_p": 0.1}))
    assert body["reasoning_effort"] == "low" and body["top_p"] == 0.9 and body["top_k"] == 5 and body["min_p"] == 0.1
    assert body["max_tokens"] == 300  # the harness passes the effective cap; the adapter sends what it is given


def test_model_settings_openai_uses_the_profiles_token_param_and_the_agent_effort_wins():
    server = make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        extra = ", token_param: max_completion_tokens, reasoning_effort: high"
        profile = make_profile(
            "openai-compatible", f"http://127.0.0.1:{server.server_address[1]}/v1", extra_endpoint=extra
        )
        adapter = OpenAICompatibleAdapter(profile, Credentials({}))
        adapter.converse(**KW)
        adapter.converse(**KW, settings=settings(reasoning_effort="low"))
        adapter.converse(**KW, settings=settings(reasoning_effort="low"), dropped=frozenset({"reasoning_effort"}))
        first, second, third = server.requests
        assert "max_tokens" not in first and first["max_completion_tokens"] == 300
        assert first["reasoning_effort"] == "high"  # the profile's, unchanged behaviour
        assert second["reasoning_effort"] == "low"
        assert "reasoning_effort" not in third  # dropped: neither the agent's nor the profile's value
    finally:
        server.shutdown()
        server.server_close()


def test_model_settings_anthropic_maps_temperature_top_p_max_tokens_and_extra():
    reply = {
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 1},
    }
    f = Fake([(200, reply), (200, reply)])
    try:
        creds = Credentials({"KEY": "k"})
        adapter = AnthropicAdapter(make_profile("anthropic", f.url, cred="env:KEY"), creds)
        adapter.converse(**KW)
        adapter.converse(**KW, settings=settings(temperature=0.5, top_p=0.8, extra={"top_k": 3}))
        plain, with_settings = (r[2] for r in f.requests)
        assert set(plain) == {"model", "max_tokens", "system", "messages"}
        assert set(with_settings) == set(plain) | {"temperature", "top_p", "top_k"}
        assert (
            with_settings["temperature"] == 0.5 and with_settings["top_p"] == 0.8 and with_settings["max_tokens"] == 300
        )
    finally:
        f.close()


class BedrockRecorder:
    def __init__(self):
        self.calls = []

    def converse(self, **kw):
        self.calls.append(kw)
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 3, "outputTokens": 1},
        }


def bedrock_profile():
    return definition().profile


def test_model_settings_bedrock_inference_config_and_additional_fields():
    client = BedrockRecorder()
    adapter = BedrockAdapter(bedrock_profile(), client=client)
    adapter.converse(**KW)
    adapter.converse(**KW, settings=settings(temperature=0.1, top_p=0.5, extra={"top_k": 9}))
    plain, with_settings = client.calls
    assert plain["inferenceConfig"] == {"maxTokens": 300} and "additionalModelRequestFields" not in plain
    assert with_settings["inferenceConfig"] == {"maxTokens": 300, "temperature": 0.1, "topP": 0.5}
    assert with_settings["additionalModelRequestFields"] == {"top_k": 9}


def test_model_settings_unsupported_never_reaches_the_wire_when_optional():
    client = BedrockRecorder()
    BedrockAdapter(bedrock_profile(), client=client).converse(
        **KW, settings=settings(seed=1, reasoning_effort="low", optional=["seed", "reasoning_effort"])
    )
    assert client.calls[0]["inferenceConfig"] == {"maxTokens": 300}
    with pytest.raises(ValueError, match="seed is not supported by the amazon-bedrock adapter"):
        BedrockAdapter(bedrock_profile(), client=client).converse(**KW, settings=settings(seed=1))


# --- variants ---


def test_model_settings_variant_merges_field_by_field():
    base = {"temperature": 0.2, "seed": 1, "extra": {"top_k": 5}}
    agent = agent_with(
        base,
        {
            "hot": {"runtime": {"model": {"temperature": 0.9}}},
            "unset": {"runtime": {"model": {"seed": None, "extra": {"min_p": 0.1}}}},
            "fresh": {"runtime": {"model": {"top_p": 0.5}}},
        },
    )
    hot = apply_variant(agent, "hot").runtime.model
    assert (hot.temperature, hot.seed, hot.extra) == (0.9, 1, {"top_k": 5})
    unset = apply_variant(agent, "unset").runtime.model
    assert (unset.temperature, unset.seed, unset.extra) == (0.2, None, {"min_p": 0.1})  # extra replaced as a field
    assert apply_variant(agent, "fresh").runtime.model.top_p == 0.5
    assert apply_variant(agent_with(None, {"v": {"runtime": {"model": {"seed": 3}}}}), "v").runtime.model.seed == 3
    assert agent.runtime.model.temperature == 0.2  # the base is untouched
    bad = agent_with({"extra": {"a": 1}, "optional": ["a"]}, {"v": {"runtime": {"model": {"extra": {}}}}})
    with pytest.raises(VariantError):
        apply_variant(bad, "v")  # the stale optional name no longer exists


# --- load and lint ---


@pytest.fixture
def env(tmp_path):
    agents = tmp_path / "agents"
    copy_research_analyst(agents)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "local-default.yaml").write_text(PROFILE.format(id="local-default", extra="max_output_tokens: 32000\n"))
    return agents, profiles


def set_model(env, model):
    path = env[0] / "research-analyst" / "agent.yaml"
    data = yaml.safe_load(path.read_text())
    data["runtime"]["model"] = model
    path.write_text(yaml.safe_dump(data))


def resolve(env):
    return Definitions(AgentRegistry(env[0]), ModelProfileRegistry(env[1])).resolve("research-analyst")


def test_model_settings_load_refuses_widening_the_cap(env):
    set_model(env, {"max_output_tokens": 64000})
    with pytest.raises(ResolveError, match=r"max_output_tokens 64000 exceeds the profile local-default cap 32000"):
        resolve(env)
    set_model(env, {"max_output_tokens": 8000})
    assert resolve(env).agent.runtime.model.max_output_tokens == 8000


def test_model_settings_load_refuses_unsupported_unless_optional(env):
    set_model(env, {"seed": 1})
    with pytest.raises(ResolveError, match="seed is not supported by the amazon-bedrock adapter"):
        resolve(env)
    set_model(env, {"seed": 1, "optional": ["seed"]})
    pinned = resolve(env)
    assert request_settings(pinned)["seed"].status == "ignored"
    assert request_settings(pinned)["seed"].value == 1


def test_model_settings_load_refuses_extra_collisions(env):
    set_model(env, {"extra": {"messages": []}})
    with pytest.raises((ResolveError, ValidationError), match="collides"):
        resolve(env)


def lint_repo_with(tmp_path, model, variants=None):
    (tmp_path / "model-profiles").mkdir(parents=True)
    (tmp_path / "model-profiles" / "p-one.yaml").write_text(
        PROFILE.format(id="p-one", extra="max_output_tokens: 32000\n")
    )
    agent = tmp_path / "agents" / "a-one"
    agent.mkdir(parents=True)
    (agent / "SYSTEM.md").write_text("hi")
    body = {
        "schema_version": "maef.dev/v1alpha1",
        "id": "a-one",
        "version": "0.1.0",
        "display_name": "A",
        "description": "d",
        "runtime": {"model_profile": "p-one", "model": model},
        "variants": variants or {},
    }
    (agent / "agent.yaml").write_text(yaml.safe_dump(body))
    return [f for f in lint_repo(tmp_path) if f.severity == "error"]


def test_model_settings_lint_runs_the_same_checks(tmp_path):
    msgs = [f.message for f in lint_repo_with(tmp_path / "a", {"max_output_tokens": 64000})]
    assert any(
        "max_output_tokens 64000 exceeds the profile p-one cap 32000; settings can only narrow" in m for m in msgs
    )
    msgs = [f.message for f in lint_repo_with(tmp_path / "b", {"seed": 1})]
    assert any("seed is not supported by the amazon-bedrock adapter" in m for m in msgs)
    assert lint_repo_with(tmp_path / "c", {"seed": 1, "optional": ["seed"]}) == []
    msgs = [f.message for f in lint_repo_with(tmp_path / "d", {"extra": {"inferenceConfig": {}}})]
    assert any("collides" in m for m in msgs)
    variant = {"v": {"runtime": {"model": {"max_output_tokens": 99999}}}}
    msgs = [f.message for f in lint_repo_with(tmp_path / "e", {"max_output_tokens": 100}, variant)]
    assert any(m.startswith("variants.v: ") and "exceeds the profile" in m for m in msgs)


# --- run-time rejection ---


@pytest.fixture
def store(tmp_path):
    s = Ledger(tmp_path / "ms.db")
    s.ensure_account("default", 5_000_000)
    return s


def run_with(store, model, adapter, tool_turns=0):
    d = definition()
    runtime = d.agent.runtime.model_copy(update={"model": model})
    d = d.model_copy(
        update={
            "agent": d.agent.model_copy(update={"runtime": runtime}),
            "profile": make_profile("openai-compatible", "http://127.0.0.1:9/v1"),
        }
    )
    budget = Budget(max_tokens=200_000, max_turns=6)
    run_id = store.admit(d, budget, prompt_bytes=1000, instruction="Q?")
    run = PreparedRun(run_id, d, budget, store.get(run_id).reserved_tokens, "Q?", Lookup())
    execute(LedgerSink(store, run_id), run, adapter)
    return store.get(run_id)


def events(run, type):
    return [e.payload for e in run.events if e.type == type]


def rejection(wire, status=400):
    return ModelHTTPError(status, "http_error", json.dumps({"error": {"message": f"Unsupported parameter: '{wire}'"}}))


class Recording(Scripted):
    def __init__(self, *steps):
        super().__init__(*steps)
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        return super().converse(**kwargs)


def test_model_settings_rejected_non_optional_ends_the_run_unscored(store):
    adapter = Recording(rejection("Temperature"))  # matched case-insensitively
    run = run_with(store, settings(temperature=0.3, seed=2), adapter)
    assert (run.status, run.terminal_reason) == ("failed", "setting_rejected")
    assert run.ending == "configuration" and ending_of("setting_rejected") == "configuration"
    (err,) = events(run, "model.error")
    assert err == {"turn": 1, "code": "setting_rejected", "setting": "temperature", "wire_name": "temperature"}
    (final,) = events(run, "run.settings")
    assert final["settings"]["temperature"]["status"] == "sent" and "reasoning_effort" not in final["settings"]
    assert len(adapter.calls) == 1


def test_model_settings_rejected_optional_is_resent_once_and_dropped_for_the_run(store):
    adapter = Recording(rejection("seed"), turn_response(tool=True), turn_response())
    run = run_with(store, settings(temperature=0.3, seed=2, optional=["seed"]), adapter)
    assert (run.status, run.terminal_reason) == ("succeeded", "completed")
    assert len(adapter.calls) == 3  # first (rejected), the resend, the next turn
    assert [c["dropped"] for c in adapter.calls] == [frozenset(), frozenset({"seed"}), frozenset({"seed"})]
    assert events(run, "model.setting_dropped") == [{"turn": 1, "setting": "seed", "wire_name": "seed"}]
    assert not events(run, "model.error")
    assert len(events(run, "model.request")) == 2  # the resend is the same turn
    (final,) = events(run, "run.settings")
    assert final["settings"]["seed"] == {"status": "rejected", "value": 2, "wire_name": "seed"}
    assert final["settings"]["temperature"]["status"] == "sent"


def test_model_settings_rejection_matching_is_conservative(store):
    # a name that only contains a setting and a 5xx stay provider errors (retried); a 401, or a 400 on turn 1 that
    # sent no tokens and names no sent setting, is a provider_auth_failed configuration ending
    for error, reason in (
        (rejection("top_k"), "provider_auth_failed"),
        (rejection("seeded"), "provider_auth_failed"),
        (rejection("seed", status=500), "provider_error"),
        (rejection("seed", status=401), "provider_auth_failed"),
        (ModelHTTPError(400, "http_error", ""), "provider_auth_failed"),
    ):
        run = run_with(store, settings(seed=2, optional=["seed"]), Recording(error))
        assert run.terminal_reason == reason, error.body
    # the profile's own cap is not an agent setting: naming it is not a setting rejection
    run = run_with(store, settings(seed=2), Recording(rejection("max_tokens")))
    assert run.terminal_reason == "provider_auth_failed" and run.ending == "configuration"


def test_model_settings_http_rejection_end_to_end_via_the_fake_server(store):
    server = make_server(0)
    server.reject = lambda body: (400, {"error": {"message": "unknown field `seed`"}}) if "seed" in body else None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        profile = make_profile("openai-compatible", f"http://127.0.0.1:{server.server_address[1]}/v1")
        adapter = OpenAICompatibleAdapter(profile, Credentials({}))
        d = definition()
        runtime = d.agent.runtime.model_copy(update={"model": settings(seed=5, optional=["seed"])})
        d = d.model_copy(update={"profile": profile, "agent": d.agent.model_copy(update={"runtime": runtime})})
        budget = Budget(max_tokens=200_000, max_turns=6)
        run_id = store.admit(d, budget, prompt_bytes=1000, instruction="Q?")
        run = PreparedRun(run_id, d, budget, store.get(run_id).reserved_tokens, "Q?", None)
        execute(LedgerSink(store, run_id), run, adapter)
        detail = store.get(run_id)
        assert detail.terminal_reason in ("completed", "turns_exhausted") or detail.status == "succeeded"
        assert [("seed" in b) for b in server.requests][:2] == [True, False]
        assert all("seed" not in b for b in server.requests[1:])
        assert events(detail, "run.settings")[0]["settings"]["seed"]["status"] == "rejected"
    finally:
        server.shutdown()
        server.server_close()


# --- the manifest ---


def test_model_settings_manifest_without_runtime_model_keeps_its_digest():
    m = build_manifest(conditions(), run_id="r")
    old = {
        "max_output_tokens": {"status": "sent", "value": 4096, "wire_name": "max_tokens"},
        **{
            n: {"status": "unset", "value": None, "wire_name": None}
            for n in ("reasoning_effort", "temperature", "top_p", "seed")
        },
    }
    dumped = json.loads(canonical_json(m.conditions.model_dump(mode="json")["settings"]))
    assert dumped == old
    assert m.sections["settings"] == hashlib.sha256(canonical_json(old)).hexdigest()
    assert verify(json.loads(m.model_dump_json())) and RunManifest.model_validate(m.model_dump(mode="json"))


def test_model_settings_manifest_reports_sent_unset_and_ignored():
    pinned = conditions().settings  # default profile: bedrock
    assert pinned["seed"].status == "unset"
    d = definition()
    runtime = d.agent.runtime.model_copy(
        update={
            "model": settings(temperature=0.4, seed=1, extra={"top_k": 2}, optional=["seed"], max_output_tokens=100)
        }
    )
    got = request_settings(d.model_copy(update={"agent": d.agent.model_copy(update={"runtime": runtime})}))
    assert (got["temperature"].status, got["temperature"].value, got["temperature"].wire_name) == (
        "sent",
        0.4,
        "inferenceConfig.temperature",
    )
    assert got["max_output_tokens"].value == 100 and got["max_output_tokens"].wire_name == "inferenceConfig.maxTokens"
    assert (got["seed"].status, got["seed"].wire_name) == ("ignored", None)
    assert got["top_k"].status == "sent" and got["top_k"].wire_name == "additionalModelRequestFields.top_k"
    assert got["top_p"].status == "unset"
