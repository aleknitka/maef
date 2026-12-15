"""Run manifest (phase 2.1): every condition of a run is recorded before the first model call and
digested, so equal digests mean equal inputs and any changed setting changes the digest."""

import json
import sqlite3

import jsonschema
import pytest

from helpers import pinned_for
from maef_api.adapters.base import ModelResponse, ToolSpec
from maef_api.artifacts import ArtifactStoreError
from maef_api.harness import LedgerSink, PreparedRun, execute
from maef_api.ledger import MIGRATIONS, Ledger, _split
from maef_api.manifest import (
    ARTIFACT_NAME,
    EVENT_TYPE,
    SETTING_NAMES,
    EnvironmentConditions,
    RunManifest,
    RuntimeConditions,
    build_conditions,
    build_manifest,
    canonical_json,
    digest_conditions,
    manifest_bytes,
    verify,
)
from maef_api.models import (
    AgentDefinition,
    Budget,
    McpServerManifest,
    ModelEndpointProfile,
    SandboxProfile,
)
from maef_api.schemas import check_schemas, schema_for

IMAGE = "docker.io/library/python@sha256:" + "a" * 64
HARNESS = ("0.1.0", "c" * 40, False)
ENV = EnvironmentConditions(
    os="Linux",
    os_release="6.0",
    machine="x86_64",
    python_implementation="CPython",
    python_version="3.12.1",
    container=RuntimeConditions(runtime="podman", version="5.0.0", rootless=True),
)


def _profile(**endpoint) -> ModelEndpointProfile:
    return ModelEndpointProfile.model_validate(
        {
            "schema_version": "maef.dev/v1alpha1",
            "id": "test-model",
            "version": "1",
            "display_name": "Test",
            "vendor": "local",
            "api_dialect": "openai-compatible",
            "credential_ref": "none:local",
            "endpoint": {
                "kind": "openai-compatible",
                "base_url": "http://127.0.0.1:11434/v1",
                "model_id": "qwen3:8b",
                **endpoint,
            },
        }
    )


def _mcp(**over) -> McpServerManifest:
    return McpServerManifest.model_validate(
        {
            "schema_version": "maef.dev/v1alpha1",
            "id": "fetch",
            "version": "1.0.0",
            "transport": "stdio",
            "image": IMAGE,
            "command": ["fetch"],
            "network": "none",
            "permission": "read-only",
            **over,
        }
    )


def inputs(**over):
    """The keyword arguments build_conditions() takes, with `over` applied. Keys: system, instruction,
    files, agent_yaml, git_rev, budget, tools, profile, sandbox, mcp, mcp_bytes, harness, env, container."""
    sandbox = over.get(
        "sandbox",
        SandboxProfile(
            schema_version="maef.dev/v1alpha1",
            id="py",
            image=IMAGE,
            cpus=1,
            memory_mb=512,
            pids_limit=64,
            workspace_mb=64,
        ),
    )
    mcp = over.get("mcp", _mcp())
    agent = AgentDefinition(
        schema_version="maef.dev/v1alpha1",
        id="tdd-engineer",
        version="0.1.0",
        display_name="T",
        description="d",
        skills=["skills/tdd.md"],
        tools=["run_command"],
        mcp_servers=[f"{mcp.id}@{mcp.version}"],
    )
    pinned = pinned_for(
        agent,
        over.get("profile", _profile()),
        instructions=over.get("system", "You write tests first."),
        files=over.get("files", {"SYSTEM.md": b"You write tests first.", "skills/tdd.md": b"red green refactor"}),
        definition_bytes=over.get("agent_yaml", b"id: tdd-engineer\n"),
        git_rev=over.get("git_rev", "abc123"),
        sandbox=sandbox,
        sandbox_digest="s" * 64,
        mcp_servers=[mcp],
        mcp_bytes=over.get("mcp_bytes", {mcp.id: b"id: fetch\n"}),
    )
    # The manifest tests pin its serialisation, so the digests stay the fixed values they always had.
    pinned = pinned.model_copy(update={"definition_digest": "d" * 64, "profile_digest": "p" * 64})
    tools = over.get(
        "tools",
        [
            ToolSpec(
                "run_command", "Run a command.", {"type": "object", "properties": {"command": {"type": "string"}}}
            ),
            ToolSpec("fetch", "Fetch a page.", {"type": "object", "properties": {"url": {"type": "string"}}}),
        ],
    )
    return {
        "pinned": pinned,
        "budget": over.get("budget", Budget(max_tokens=100_000, max_turns=10)),
        "instruction": over.get("instruction", "Implement bowling scoring."),
        "tools": tools,
        "tool_servers": over.get("tool_servers", {"fetch": "fetch"}),
        "container": over.get("container"),
        "harness": over.get("harness", HARNESS),
        "env": over.get("env", ENV),
    }


def conditions(**over):
    kw = inputs(**over)
    return build_conditions(kw.pop("pinned"), kw.pop("budget"), kw.pop("instruction"), kw.pop("tools"), **kw)


def digest(**over) -> str:
    return digest_conditions(conditions(**over))[0]


# --- determinism ---


def test_same_inputs_same_digest_and_volatile_fields_are_not_digested():
    a = build_manifest(conditions(), run_id="run-a", record_transcript=False)
    b = build_manifest(conditions(), run_id="run-b", record_transcript=True)
    assert a.digest == b.digest and a.sections == b.sections
    assert a.context.run_id != b.context.run_id
    assert a.context.record_transcript != b.context.record_transcript


def test_digest_is_sha256_of_canonical_conditions_and_recomputable_from_the_stored_bytes():
    m = build_manifest(conditions(), run_id="r")
    stored = json.loads(manifest_bytes(m))
    import hashlib

    assert hashlib.sha256(canonical_json(stored["conditions"])).hexdigest() == m.digest
    assert set(m.sections) == set(stored["conditions"])
    assert verify(stored)


def test_stored_bytes_are_canonical():
    m = build_manifest(conditions(), run_id="r")
    data = manifest_bytes(m)
    assert data == canonical_json(json.loads(data))


def test_tampered_manifest_fails_verification():
    stored = json.loads(manifest_bytes(build_manifest(conditions(), run_id="r")))
    stored["conditions"]["prompt"]["system"] = "Something else."
    assert not verify(stored)
    assert not verify({"not": "a manifest"})


# --- every condition changes the digest ---

SENSITIVE = {
    "system prompt": {"system": "You write code."},
    "first message": {"instruction": "Implement tennis scoring."},
    "skill file bytes": {"files": {"SYSTEM.md": b"You write tests first.", "skills/tdd.md": b"red green"}},
    "agent.yaml bytes": {"agent_yaml": b"id: tdd-engineer\nversion: 2\n"},
    "git revision": {"git_rev": "def456"},
    "budget turns": {"budget": Budget(max_tokens=100_000, max_turns=11)},
    "budget tokens": {"budget": Budget(max_tokens=100_001, max_turns=10)},
    "tool description": {
        "tools": [
            ToolSpec(
                "run_command", "Run a shell command.", {"type": "object", "properties": {"command": {"type": "string"}}}
            ),
            ToolSpec("fetch", "Fetch a page.", {"type": "object", "properties": {"url": {"type": "string"}}}),
        ]
    },
    "tool schema": {
        "tools": [
            ToolSpec("run_command", "Run a command.", {"type": "object", "properties": {"cmd": {"type": "string"}}}),
            ToolSpec("fetch", "Fetch a page.", {"type": "object", "properties": {"url": {"type": "string"}}}),
        ]
    },
    "tool order": {
        "tools": [
            ToolSpec("fetch", "Fetch a page.", {"type": "object", "properties": {"url": {"type": "string"}}}),
            ToolSpec(
                "run_command", "Run a command.", {"type": "object", "properties": {"command": {"type": "string"}}}
            ),
        ]
    },
    "tool server": {"tool_servers": {}},
    "model id": {"profile": _profile(model_id="qwen3:14b")},
    "base url": {"profile": _profile(base_url="http://127.0.0.1:1234/v1")},
    "reasoning effort": {"profile": _profile(reasoning_effort="low")},
    "token parameter": {"profile": _profile(token_param="max_completion_tokens")},
    "sandbox image": {
        "sandbox": SandboxProfile(
            schema_version="maef.dev/v1alpha1",
            id="py",
            image=IMAGE.replace("a" * 64, "b" * 64),
            cpus=1,
            memory_mb=512,
            pids_limit=64,
            workspace_mb=64,
        )
    },
    "sandbox memory": {
        "sandbox": SandboxProfile(
            schema_version="maef.dev/v1alpha1",
            id="py",
            image=IMAGE,
            cpus=1,
            memory_mb=1024,
            pids_limit=64,
            workspace_mb=64,
        )
    },
    "mcp manifest bytes": {"mcp_bytes": {"fetch": b"id: fetch\nversion: 1.0.1\n"}},
    "mcp network": {"mcp": _mcp(network="allowlist", allowed_hosts=["example.com"])},
    "harness version": {"harness": ("0.2.0", "c" * 40, False)},
    "harness commit": {"harness": ("0.1.0", "e" * 40, False)},
    "harness dirty": {"harness": ("0.1.0", "c" * 40, True)},
    "python version": {"env": ENV.model_copy(update={"python_version": "3.13.0"})},
    "os release": {"env": ENV.model_copy(update={"os_release": "6.1"})},
    "container runtime version": {
        "env": ENV.model_copy(update={"container": RuntimeConditions(runtime="podman", version="5.1.0", rootless=True)})
    },
    "container runtime": {
        "env": ENV.model_copy(update={"container": RuntimeConditions(runtime="docker", version="5.0.0", rootless=True)})
    },
}


@pytest.mark.parametrize("change", list(SENSITIVE), ids=list(SENSITIVE))
def test_a_changed_condition_changes_the_digest(change):
    assert digest(**SENSITIVE[change]) != digest()


def test_profile_max_output_tokens_changes_the_digest():
    base = _profile()
    capped = ModelEndpointProfile.model_validate({**base.model_dump(mode="json"), "max_output_tokens": 2048})
    assert digest(profile=capped) != digest(profile=base)


def test_only_the_changed_section_digest_moves():
    a = conditions()
    b = conditions(instruction="Implement tennis scoring.")
    _, sa = digest_conditions(a)
    _, sb = digest_conditions(b)
    assert {k for k in sa if sa[k] != sb[k]} == {"prompt"}


# --- what is recorded ---


def test_request_settings_list_every_known_setting_as_sent_or_unset():
    c = conditions(profile=_profile(reasoning_effort="high", token_param="max_completion_tokens"))
    assert set(c.settings) == set(SETTING_NAMES)
    assert c.settings["max_output_tokens"].model_dump() == {
        "status": "sent",
        "value": 4096,
        "wire_name": "max_completion_tokens",
    }
    assert c.settings["reasoning_effort"].value == "high"
    assert all(c.settings[n].status == "unset" for n in ("temperature", "top_p", "seed"))


def test_files_mcp_and_sandbox_are_pinned_by_digest():
    c = conditions()
    assert set(c.agent.files) == {"agent.yaml", "SYSTEM.md", "skills/tdd.md", "mcp-servers/fetch.yaml"}
    assert c.sandbox is not None and c.sandbox.image_pinned and c.sandbox.image_digest == "a" * 64
    assert [m.id for m in c.mcp_servers] == ["fetch"]
    assert [t.server for t in c.tools] == [None, "fetch"]


def test_unpinned_image_is_recorded_as_such():
    tagged = SandboxProfile(
        schema_version="maef.dev/v1alpha1",
        id="py",
        image="python:3.12",
        cpus=1,
        memory_mb=512,
        pids_limit=64,
        workspace_mb=64,
    )
    c = conditions(sandbox=tagged)
    assert c.sandbox is not None and not c.sandbox.image_pinned and c.sandbox.image_digest is None


def test_no_credential_value_can_appear():
    text = manifest_bytes(build_manifest(conditions(), run_id="r")).decode()
    assert "none:local" in text  # the reference name only
    assert "Authorization" not in text and "Bearer" not in text


def test_container_info_is_recorded_from_the_process_when_env_is_not_given():
    kw = inputs(container={"runtime": "fake", "version": "0", "rootless": True})
    kw.pop("env")
    c = build_conditions(kw.pop("pinned"), kw.pop("budget"), kw.pop("instruction"), kw.pop("tools"), **kw)
    assert c.environment.container.runtime == "fake"
    assert c.environment.python_version  # the running interpreter


# --- schema ---


def test_manifest_validates_against_its_model_and_the_committed_schema_is_current():
    stored = json.loads(manifest_bytes(build_manifest(conditions(), run_id="r")))
    assert RunManifest.model_validate(stored).digest == stored["digest"]
    assert schema_for("run-manifest")["title"] == "RunManifest"
    assert "run-manifest" not in check_schemas()


def test_manifest_matches_the_committed_json_schema():
    stored = json.loads(manifest_bytes(build_manifest(conditions(), run_id="r")))
    jsonschema.validate(stored, schema_for("run-manifest"))


# --- in a run ---


class Answer:
    def __init__(self):
        self.calls = []

    def converse(self, **kw):
        self.calls.append(kw)
        return ModelResponse("Done.", (), "end_turn", 100, 10)


@pytest.fixture
def store(ledger_target):
    """SQLite always; Postgres too under `-m pg`."""
    s = Ledger(ledger_target("manifest.db"))
    s.ensure_account("default", 10_000_000)
    return s


def _run(store, instruction="Question?", sink=None):
    pinned = inputs()["pinned"].model_copy(update={"sandbox": None, "mcp_servers": [], "mcp_bytes": {}})
    budget = Budget(max_tokens=500_000, max_turns=1)
    run_id = store.admit(pinned, budget, prompt_bytes=len(instruction) + 50, instruction=instruction)
    run = PreparedRun(run_id, pinned, budget, store.get(run_id).reserved_tokens, instruction)
    adapter = Answer()
    sink = sink or LedgerSink(store, run_id)
    execute(sink, run, adapter)
    return store.get(run_id), adapter, sink


def test_manifest_is_stored_before_the_first_model_call_and_on_the_run_record(store):
    detail, _adapter, sink = _run(store)
    types = [e.type for e in detail.events]
    assert types.index(EVENT_TYPE) < types.index("model.request")
    event = next(e.payload for e in detail.events if e.type == EVENT_TYPE)
    assert detail.manifest_digest == event["digest"]
    ref = next(a for a in store.artifacts(detail.id) if a.name == ARTIFACT_NAME)
    assert event["artifact_digest"] == ref.digest and ref.mime == "application/json"
    stored = json.loads(sink.artifacts.read(ref.digest))
    assert verify(stored) and stored["digest"] == detail.manifest_digest
    assert stored["context"]["run_id"] == detail.id


def test_manifest_records_what_the_model_actually_received(store):
    detail, adapter, sink = _run(store)
    ref = next(a for a in store.artifacts(detail.id) if a.name == ARTIFACT_NAME)
    c = json.loads(sink.artifacts.read(ref.digest))["conditions"]
    call = adapter.calls[0]
    assert c["prompt"]["system"] == call["system"]
    assert c["prompt"]["first_message"] == call["messages"][0].text
    assert [t["name"] for t in c["tools"]] == [t.name for t in call["tools"]]
    assert c["settings"]["max_output_tokens"]["value"] == call["max_output_tokens"]


def test_two_runs_with_the_same_inputs_share_a_digest_and_a_changed_input_does_not(store):
    a, _, _ = _run(store)
    b, _, _ = _run(store)
    c, _, _ = _run(store, instruction="Another question?")
    assert a.id != b.id and a.manifest_digest == b.manifest_digest
    assert c.manifest_digest != a.manifest_digest


def test_a_run_whose_manifest_cannot_be_stored_never_calls_the_model(store):
    class BrokenStore(LedgerSink):
        def upload(self, name, mime, data):
            if name == ARTIFACT_NAME:
                raise ArtifactStoreError("disk full")
            return super().upload(name, mime, data)

    pinned = inputs()["pinned"].model_copy(update={"sandbox": None, "mcp_servers": [], "mcp_bytes": {}})
    budget = Budget(max_tokens=500_000, max_turns=1)
    run_id = store.admit(pinned, budget, prompt_bytes=60, instruction="Q?")
    run = PreparedRun(run_id, pinned, budget, store.get(run_id).reserved_tokens, "Q?")
    adapter = Answer()
    execute(BrokenStore(store, run_id), run, adapter)
    detail = store.get(run_id)
    assert adapter.calls == []
    assert (detail.status, detail.terminal_reason, detail.ending) == ("failed", "artifact_error", "infrastructure")
    assert detail.manifest_digest is None
    assert any(e.type == "manifest.failed" for e in detail.events)


# --- ledger ---


def test_ledger_keeps_the_first_well_formed_digest(store):
    detail, _, _ = _run(store)
    first = detail.manifest_digest
    store.append(detail.id, EVENT_TYPE, {"digest": "f" * 64})
    store.append(detail.id, EVENT_TYPE, {"digest": "not-hex"})
    assert store.get(detail.id).manifest_digest == first


def test_malformed_digest_is_not_copied(store):
    pinned = inputs()["pinned"]
    run_id = store.admit(pinned, Budget(max_tokens=500_000, max_turns=1), prompt_bytes=60, instruction="Q?")
    store.append(run_id, EVENT_TYPE, {"digest": "F" * 64})
    store.append(run_id, EVENT_TYPE, {"digest": 42})
    assert store.get(run_id).manifest_digest is None


def test_an_existing_database_gains_the_columns(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(MIGRATIONS[:8], start=1):  # the schema before manifest_digest, variant and experiments
        for statement in _split(script):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version={n}")
    conn.close()
    ledger = Ledger(path)
    ledger.ensure_account("default", 1_000_000)
    run_id = ledger.admit(
        inputs()["pinned"], Budget(max_tokens=500_000, max_turns=1), prompt_bytes=60, instruction="Q?"
    )
    assert ledger.get(run_id).manifest_digest is None
    assert ledger.get(run_id).variant is None


def _leaves(value, prefix=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, f"{prefix}.{key}" if prefix else key)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _leaves(item, f"{prefix}[{index}]")
    else:
        yield prefix, value


def test_two_container_runtimes_differ_only_in_the_runtime_fields():
    """A.7: the manifest records which runtime ran (so it can be checked as a confounder), and nothing else
    changes with it."""
    from maef_api.manifest import build_conditions, digest_conditions

    # env=None: let build_conditions derive the environment from the runtime, as the worker does.
    one = build_conditions(**inputs(container={"runtime": "podman", "version": "5.7.0", "rootless": True}, env=None))
    two = build_conditions(**inputs(container={"runtime": "docker", "version": "29.0.0", "rootless": True}, env=None))
    first, second = dict(_leaves(one.model_dump(mode="json"))), dict(_leaves(two.model_dump(mode="json")))
    assert {path for path in first if first[path] != second.get(path)} == {
        "environment.container.runtime",
        "environment.container.version",
    }
    _digest, sections = digest_conditions(one)
    _other, other_sections = digest_conditions(two)
    assert {k for k in sections if sections[k] != other_sections[k]} == {"environment"}


def test_plugin_hooks_are_recorded_as_not_run():
    """2.9: only the Claude Code harness runs plugin hooks; the manifest says which ones did not run, and a
    run without hook-bearing plugins is unchanged."""
    from helpers import repin
    from maef_api.components import ResolvedComponent

    hook = ResolvedComponent(
        kind="plugin",
        name="bundle",
        version="1.0.0",
        digest="sha256:" + "a" * 64,
        source="plugin/bundle@1.0.0",
        contributes=["hooks"],
    )
    plain = build_conditions(**inputs())
    assert plain.harness.hooks_not_run == [] and "hooks_not_run" not in plain.model_dump(mode="json")["harness"]
    hooked = build_conditions(**{**inputs(), "pinned": repin(inputs()["pinned"], components=[hook])})
    assert hooked.harness.hooks_not_run == ["bundle"]
