"""Provider pinning (maef#2.3): the request body, a mismatch ending the run as an unscored infrastructure loss,
the fallback warning, the manifest and the lint warning."""

import threading

import pytest
import yaml
from pydantic import ValidationError

from fake_model import make_server
from maef_api.adapters.base import Message, ModelResponse, ToolCall
from maef_api.adapters.openai_compatible import OpenAICompatibleAdapter
from maef_api.endings import ending_of
from maef_api.harness import LedgerSink, PreparedRun, execute
from maef_api.ledger import Ledger
from maef_api.lint import lint_repo
from maef_api.manifest import build_manifest, request_settings  # noqa: F401
from maef_api.models import Budget, ModelEndpointProfile, ProviderPin, ServedModel
from test_http_adapters import make_profile
from test_manifest import conditions
from test_run_execution import definition
from test_transcript import Lookup, Scripted

KW = dict(system="s", messages=[Message("user", "hi")], tools=[], max_output_tokens=10, timeout_seconds=5)
PIN = {"order": ["Parasail", "DeepInfra"], "allow_fallbacks": False}


def pinned_profile(pin, base_url="http://127.0.0.1:9/v1"):
    return make_profile("openai-compatible", base_url).model_copy(
        update={"provider_pin": ProviderPin.model_validate(pin) if pin else None}
    )


def request_body(pin):
    server = make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        profile = pinned_profile(pin, f"http://127.0.0.1:{server.server_address[1]}/v1")
        from maef_api.credentials import Credentials

        OpenAICompatibleAdapter(profile, Credentials({})).converse(**KW)
        return server.requests[0]
    finally:
        server.shutdown()
        server.server_close()


def test_pin_request_body_carries_provider_exactly_as_configured():
    assert request_body(PIN)["provider"] == {"order": ["Parasail", "DeepInfra"], "allow_fallbacks": False}
    assert request_body({"order": ["X"]})["provider"] == {"order": ["X"], "allow_fallbacks": False}
    assert request_body({"order": ["X"], "allow_fallbacks": True})["provider"]["allow_fallbacks"] is True


def test_pin_absent_sends_no_provider_key():
    assert "provider" not in request_body(None)


# --- the harness ---


def turn(provider, *, tool=False):
    return ModelResponse(
        text="" if tool else "done",
        tool_calls=(ToolCall("c1", "lookup", {"key": "k"}),) if tool else (),
        stop_reason="tool_use" if tool else "end_turn",
        input_tokens=10,
        output_tokens=5,
        served=ServedModel(provider=provider),
    )


@pytest.fixture
def store(tmp_path):
    s = Ledger(tmp_path / "pin.db")
    s.ensure_account("default", 5_000_000)
    return s


def run_pinned(store, pin, *providers):
    d = definition()
    d = d.model_copy(update={"profile": d.profile.model_copy(update={"provider_pin": ProviderPin.model_validate(pin)})})
    budget = Budget(max_tokens=200_000, max_turns=5)
    run_id = store.admit(d, budget, prompt_bytes=1000, instruction="Q?")
    run = PreparedRun(run_id, d, budget, store.get(run_id).reserved_tokens, "Q?", Lookup())
    script = [turn(p, tool=i < len(providers) - 1) for i, p in enumerate(providers)]
    execute(LedgerSink(store, run_id), run, Scripted(*script))
    return store.get(run_id)


def events(run, type):
    return [e.payload for e in run.events if e.type == type]


def test_pin_mismatch_is_provider_mismatch_with_expected_and_served(store):
    run = run_pinned(store, PIN, "Other", "Parasail")
    assert (run.status, run.terminal_reason) == ("failed", "provider_mismatch")
    assert run.ending == "infrastructure" and ending_of(run.terminal_reason) == "infrastructure"
    (err,) = events(run, "model.error")
    assert err == {"turn": 1, "code": "provider_mismatch", "expected": ["Parasail", "DeepInfra"], "served": "Other"}
    assert len(events(run, "model.request")) == 1  # ended on the first mismatching turn


def test_pin_fallbacks_allowed_completes_and_records_a_warning(store):
    run = run_pinned(store, {**PIN, "allow_fallbacks": True}, "Other", "Parasail")
    assert (run.status, run.terminal_reason) == ("succeeded", "completed")
    first, second = events(run, "model.response")
    assert first["provider_pin_warning"] == {"expected": ["Parasail", "DeepInfra"], "served": "Other"}
    assert "provider_pin_warning" not in second
    assert not events(run, "model.error")


def test_pin_no_provider_reported_completes_without_extras(store):
    run = run_pinned(store, PIN, None, None)
    assert (run.status, run.terminal_reason) == ("succeeded", "completed")
    assert all("provider_pin_warning" not in p for p in events(run, "model.response"))


def test_pin_match_is_case_insensitive_and_exact(store):
    assert run_pinned(store, PIN, "parasail", "DEEPINFRA").terminal_reason == "completed"
    assert run_pinned(store, PIN, "Parasail-EU", "Parasail").terminal_reason == "provider_mismatch"  # no prefix match


# --- manifest ---


def test_pin_manifest_shows_null_when_unset_and_the_value_when_set():
    from test_manifest import _profile

    assert conditions().model.provider_pin is None
    assert build_manifest(conditions(), run_id="r", record_transcript=False).conditions.model.provider_pin is None
    pinned = _profile().model_copy(update={"provider_pin": ProviderPin.model_validate(PIN)})
    assert conditions(profile=pinned).model.provider_pin == PIN


# --- profile validation and lint ---

PROFILE_YAML = """
schema_version: maef.dev/v1alpha1
id: p-pin
version: 0.1.0
display_name: T
vendor: T
api_dialect: openai-compatible
endpoint: {{kind: openai-compatible, base_url: "{url}", model_id: m-1}}
credential_ref: env:KEY
provider_pin: {pin}
"""


def test_pin_profile_yaml_validates_and_rejects_an_empty_order():
    ok = ModelEndpointProfile.model_validate(
        yaml.safe_load(PROFILE_YAML.format(url="https://openrouter.ai/api/v1", pin="{order: [Parasail]}"))
    )
    assert ok.provider_pin == ProviderPin(order=["Parasail"], allow_fallbacks=False)
    with pytest.raises(ValidationError):
        ModelEndpointProfile.model_validate(
            yaml.safe_load(PROFILE_YAML.format(url="https://openrouter.ai/api/v1", pin="{order: []}"))
        )
    with pytest.raises(ValidationError):
        ModelEndpointProfile.model_validate(
            yaml.safe_load(PROFILE_YAML.format(url="https://openrouter.ai/api/v1", pin="{order: [A], extra: 1}"))
        )


def lint_profile(tmp_path, url):
    (tmp_path / "model-profiles").mkdir()
    (tmp_path / "model-profiles" / "p-pin.yaml").write_text(PROFILE_YAML.format(url=url, pin="{order: [Parasail]}"))
    return lint_repo(tmp_path)


def test_pin_lint_warns_on_a_non_openrouter_endpoint(tmp_path):
    findings = lint_profile(tmp_path, "https://api.openai.com/v1")
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "provider_pin is only honoured by OpenRouter; p-pin uses api.openai.com")
    ]


def test_pin_lint_is_quiet_on_openrouter(tmp_path):
    assert lint_profile(tmp_path, "https://openrouter.ai/api/v1") == []


def test_manifest_without_pin_omits_the_key_and_still_verifies_pin():
    """An unset pin is left out of the stored manifest, so manifests stored before 2.3 keep their digest."""
    from maef_api.manifest import verify

    stored = build_manifest(conditions(), run_id="r", record_transcript=False).model_dump(mode="json")
    assert "provider_pin" not in stored["conditions"]["model"]
    assert verify(stored)
    from test_manifest import _profile

    pinned = _profile().model_copy(update={"provider_pin": ProviderPin.model_validate(PIN)})
    stored_pinned = build_manifest(conditions(profile=pinned), run_id="r", record_transcript=False).model_dump(
        mode="json"
    )
    assert stored_pinned["conditions"]["model"]["provider_pin"] == PIN and verify(stored_pinned)
