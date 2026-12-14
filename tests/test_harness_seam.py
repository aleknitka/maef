"""The harness seam (H.2): `runtime.harness` in the schema, lint and variants; run.json; the exit-code contract; the
manifest; and the worker path on a fake sandbox (proxy session, run.json, outputs, key revoked, container removed).
Everything here is local: the fake sandbox, the fake model and a proxy on a Unix socket. No container runs."""

import http.client
import json
import os
import socket
import stat
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from helpers import repin
from maef_api import harnesses
from maef_api.adapters.base import ModelResponse
from maef_api.channel import LocalChannel
from maef_api.endings import AGENT_REASONS, INFRASTRUCTURE_REASONS, ending_of
from maef_api.harness import PreparedRun
from maef_api.harness_run import ModelProxyHost, build_run_json, harness_ending, stage_run_files
from maef_api.ledger import Ledger
from maef_api.lint import lint_repo
from maef_api.manifest import build_conditions, build_manifest, digest_conditions, verify
from maef_api.models import AgentDefinition, Budget, SandboxProfile
from maef_api.sandbox import ExecResult, FakeSandbox
from maef_api.variants import VariantError, apply_variant
from maef_api.worker import Worker
from test_authoring import AGENT_FILE, has_error, repo, rewrite  # noqa: F401  (repo is a fixture)
from test_manifest import conditions, inputs
from test_run_execution import definition

KEY_FIELDS = ("OPENAI_API_KEY", "MAEF_RUN_KEY")

# --- schema, lint, variants ---


def runtime(**kw):
    return {"harness": "stub", **kw}


def agent_with(**kw) -> AgentDefinition:
    return AgentDefinition(
        schema_version="maef.dev/v1alpha1", id="demo", version="0.1.0", display_name="D", description="d", **kw
    )


def test_harness_seam_default_is_maef_with_no_options():
    a = agent_with()
    assert (a.runtime.harness, a.runtime.harness_options) == ("maef", {})
    assert harnesses.get("maef") is not None and not harnesses.get("maef").external


def test_harness_seam_unknown_harness_is_refused_at_load():
    with pytest.raises(ValidationError, match="unknown harness 'nope'"):
        agent_with(runtime={"harness": "nope"})


@pytest.mark.parametrize(
    ("harness", "options", "message"),
    [
        ("maef", {"anything": 1}, "harness_options for maef"),
        ("stub", {"max_chars": 0}, "max_chars"),
        ("stub", {"max_chars": "ten"}, "max_chars"),
        ("stub", {"surprise": True}, "surprise"),
        ("deepagents", {"subagents": "maybe"}, "subagents"),
        ("deepagents", {"surprise": True}, "surprise"),
        ("strands", {"skills_mode": "always"}, "skills_mode"),
        ("strands", {"surprise": True}, "surprise"),
        ("claude-code", {"surprise": True}, "surprise"),
        ("codex", {"surprise": True}, "surprise"),
    ],
)
def test_harness_seam_bad_options_are_refused_at_load(harness, options, message):
    with pytest.raises(ValidationError, match=message):
        agent_with(runtime={"harness": harness, "harness_options": options})


def test_harness_seam_valid_options_and_mcp_limit():
    a = agent_with(runtime=runtime(harness_options={"max_chars": 100}))
    assert a.runtime.harness_options == {"max_chars": 100}
    with pytest.raises(ValidationError, match="cannot use mcp_servers"):
        agent_with(runtime=runtime(), mcp_servers=["fetch@0.3.0"])


def test_deepagents_harness_entry_records_its_framework():
    entry = harnesses.get("deepagents")
    assert entry is not None and entry.external
    assert (entry.framework, entry.framework_version) == ("deepagents", "0.7.49 (langgraph 1.3.3)")
    assert harnesses.problems("deepagents", {"subagents": False, "planning": True}) == []
    assert harnesses.problems("deepagents", {}, ["fetch@0.3.0"]) == []  # MCP: H.5


def test_strands_harness_entry_records_its_framework():
    entry = harnesses.get("strands")
    assert entry is not None and entry.external
    assert (entry.framework, entry.framework_version) == ("strands-agents", "1.69.0")
    assert harnesses.problems("strands", {"skills_mode": "inline"}) == []
    assert harnesses.problems("strands", {}, ["fetch@0.3.0"]) == []  # MCP: H.5


def test_claude_code_harness_entry_records_its_framework():
    entry = harnesses.get("claude-code")
    assert entry is not None and entry.external
    assert (entry.framework, entry.framework_version) == ("claude-code", "2.1.346")
    assert harnesses.problems("claude-code", {}) == []
    assert harnesses.problems("claude-code", {}, ["fetch@0.3.0"])  # MCP for this CLI is not wired yet


def test_codex_harness_entry_records_its_framework():
    entry = harnesses.get("codex")
    assert entry is not None and entry.external
    assert (entry.framework, entry.framework_version) == ("codex", "0.177.4")
    assert harnesses.problems("codex", {}) == []
    assert harnesses.problems("codex", {}, ["fetch@0.3.0"])  # MCP for this CLI is not wired yet


def test_harness_seam_lint_refuses_unknown_harness_and_bad_options(repo):  # noqa: F811
    rewrite(repo / AGENT_FILE, lambda t: t + "runtime:\n  harness: nope\n")
    assert has_error(lint_repo(repo), AGENT_FILE, "unknown harness 'nope'")
    rewrite(
        repo / AGENT_FILE, lambda t: t.replace("harness: nope", "harness: stub\n  harness_options: {max_chars: -1}")
    )
    assert has_error(lint_repo(repo), AGENT_FILE, "max_chars")


def test_harness_seam_variant_overrides_harness_and_options():
    base = agent_with(
        variants={
            "stubbed": {"runtime": {"harness": "stub", "harness_options": {"max_chars": 5}}},
            "cleared": {"runtime": {"harness": "maef", "harness_options": {}}},
            "bad": {"runtime": {"harness": "stub", "harness_options": {"nope": 1}}},
            "unknown": {"runtime": {"harness": "nope"}},
            "inherit": {"budget": {"max_tokens": 10}},
        }
    )
    stubbed = apply_variant(base, "stubbed")
    assert (stubbed.runtime.harness, stubbed.runtime.harness_options) == ("stub", {"max_chars": 5})
    assert apply_variant(base, "inherit").runtime.harness == "maef"
    on_stub = base.model_copy(update={"runtime": base.runtime.model_copy(update={"harness": "stub"})})
    on_stub = on_stub.model_copy(update={"variants": base.variants})
    assert apply_variant(on_stub, "cleared").runtime.harness == "maef"
    for name in ("bad", "unknown"):
        with pytest.raises(VariantError) as caught:
            apply_variant(base, name)
        assert caught.value.code == "invalid_variant"


# --- run.json ---


def stub_run(skills=(), options=None, **budget_kw) -> PreparedRun:
    d = definition()
    files = {"SYSTEM.md": b"You are an analyst.", **{s: f"skill {s}".encode() for s in skills}}
    a = AgentDefinition(
        **{
            **d.agent.model_dump(),
            "skills": list(skills),
            "tools": ["current_time", "read_agent_file"],
            "runtime": {**d.agent.runtime.model_dump(), "harness": "stub", "harness_options": options or {}},
        }
    )
    pinned = repin(d, a, files=files)
    budget = Budget(max_tokens=50_000, max_turns=3, **budget_kw)
    return PreparedRun("run-1", pinned, budget, 40_000, "Do the thing.")


def test_harness_seam_run_json_contents_and_no_key():
    run = stub_run(skills=["skills/a/SKILL.md"], options={"max_chars": 9})
    doc = build_run_json(run, [])
    assert doc["schema_version"] == "1" and doc["run_id"] == "run-1"
    assert doc["instruction"] == "Do the thing." and doc["system_prompt"] == "You are an analyst."
    assert doc["skills"] == ["/maef/skills/skills/a/SKILL.md"]
    assert doc["harness_options"] == {"max_chars": 9} and doc["output_dir"] == "/workspace/out"
    assert doc["limits"]["max_tokens"] == 50_000 and doc["limits"]["max_turns"] == 3
    assert {"max_duration_seconds", "exec_timeout_seconds", "max_tool_result_bytes"} <= set(doc["limits"])
    assert "temperature" in doc["model_settings"]
    text = json.dumps(doc)
    for forbidden in ("api_key", "bearer", "OPENAI", "sk-"):
        assert forbidden.lower() not in text.lower()


def test_harness_seam_run_json_renders_inline_skills_into_the_prompt():
    run = stub_run(skills=["skills/a.md"])
    inline = run.pinned.agent.runtime.model_copy(update={"skills_mode": "inline"})
    run = PreparedRun(
        run.run_id,
        run.pinned.model_copy(update={"agent": run.pinned.agent.model_copy(update={"runtime": inline})}),
        run.budget,
        run.reserved_tokens,
        run.instruction,
    )
    assert '<skill path="skills/a.md">' in build_run_json(run, [])["system_prompt"]


def test_harness_seam_staged_files_hold_run_json_and_the_skills(tmp_path):
    run = stub_run(skills=["skills/a/SKILL.md"])
    root = stage_run_files(run, build_run_json(run, []))
    try:
        assert json.loads((root / "run.json").read_text())["run_id"] == "run-1"
        assert (root / "skills/skills/a/SKILL.md").read_bytes() == b"skill skills/a/SKILL.md"
        assert root.stat().st_mode & 0o755 == 0o755 and (root / "run.json").stat().st_mode & 0o044
    finally:
        import shutil

        shutil.rmtree(root)


def test_harness_seam_staging_refuses_a_skill_path_that_escapes(tmp_path):
    run = stub_run()
    bad = run.pinned.agent.model_copy(update={"skills": ["../escape.md"]})
    run = PreparedRun(
        "r",
        run.pinned.model_copy(update={"agent": bad, "files": {"../escape.md": b"x"}}),
        run.budget,
        1,
        "i",
    )
    with pytest.raises(ValueError, match="skill_path_invalid"):
        stage_run_files(run, {})


# --- exit codes ---

NO = {"timed_out": False, "stopped": False, "truncated": False, "cancel_requested": False, "proxy_ended": None}


@pytest.mark.parametrize(
    ("code", "over", "expected"),
    [
        (0, {}, ("succeeded", "completed")),
        (1, {}, ("failed", "harness_failed")),
        (2, {}, ("failed", "harness_error:2")),
        (137, {}, ("failed", "harness_error:137")),
        (0, {"timed_out": True}, ("failed", "duration_exhausted")),
        (-1, {"timed_out": True}, ("failed", "duration_exhausted")),
        (0, {"truncated": True}, ("failed", "harness_error:output_limit")),
        (-1, {}, ("failed", "harness_error:killed")),
        (1, {"cancel_requested": True}, ("cancelled", "cancelled_by_user")),
        (
            0,
            {"cancel_requested": True, "proxy_ended": ("failed", "tokens_exhausted")},
            ("cancelled", "cancelled_by_user"),
        ),
        (1, {"proxy_ended": ("failed", "tokens_exhausted")}, ("failed", "tokens_exhausted")),
        (0, {"proxy_ended": ("failed", "provider_error")}, ("failed", "provider_error")),
        (-1, {"stopped": True, "proxy_ended": ("cancelled", "cancelled_by_user")}, ("cancelled", "cancelled_by_user")),
    ],
)
def test_harness_seam_exit_code_mapping(code, over, expected):
    assert harness_ending(code, **{**NO, **over}) == expected


def test_harness_seam_new_endings_are_classified():
    assert "harness_failed" in AGENT_REASONS and ending_of("harness_failed") == "agent"
    assert "harness_error" in INFRASTRUCTURE_REASONS and ending_of("harness_error:137") == "infrastructure"
    assert ending_of("model_proxy_unavailable") == "infrastructure"


# --- the manifest ---

MAEF_DIGEST = "739e09320e9fae4555d45dfe22c8e86d6b67b373090fb7a2b7bbb219ae2689ad"  # before H.2
MAEF_HARNESS_SECTION = "34074b163567cc3194b709da5ea470b75251668272a5d9a2a95e66ab3fc89ad1"


def test_harness_seam_maef_manifest_digests_are_unchanged():
    c = conditions()
    digest, sections = digest_conditions(c)
    assert (digest, sections["harness"]) == (MAEF_DIGEST, MAEF_HARNESS_SECTION)
    stored = build_manifest(c, run_id="r").model_dump(mode="json")
    assert set(stored["conditions"]["harness"]) == {
        "name",
        "version",
        "source_commit",
        "source_dirty",
        "skills_mode",
        "exec_timeout_seconds",
        "max_tool_result_bytes",
    }
    assert stored["conditions"]["harness"]["name"] == "maef" and verify(stored)


def test_harness_seam_manifest_records_the_external_harness():
    kw = inputs()
    pinned = kw.pop("pinned")
    stub_runtime = pinned.agent.runtime.model_copy(update={"harness": "stub", "harness_options": {"max_chars": 7}})
    pinned = pinned.model_copy(update={"agent": pinned.agent.model_copy(update={"runtime": stub_runtime})})
    c = build_conditions(pinned, kw.pop("budget"), kw.pop("instruction"), kw.pop("tools"), **kw)
    h = c.harness
    assert (h.name, h.framework, h.framework_version, h.options) == ("stub", "python-stdlib", "1", {"max_chars": 7})
    assert h.image == harnesses.STUB_IMAGE and h.image_pinned is False and h.image_digest is None
    assert digest_conditions(c)[0] != MAEF_DIGEST
    stored = build_manifest(c, run_id="r").model_dump(mode="json")
    assert stored["conditions"]["harness"]["options"] == {"max_chars": 7} and verify(stored)


# --- the worker path on a fake sandbox ---

PROFILE = SandboxProfile(
    schema_version="maef.dev/v1alpha1",
    id="restricted-local",
    image="docker.io/library/busybox:1.37",
    cpus=1,
    memory_mb=64,
    pids_limit=32,
    workspace_mb=8,
)


class StubModel:
    def __init__(self):
        self.calls = 0

    def converse(self, **kw):
        self.calls += 1
        return ModelResponse(text="answer", tool_calls=(), stop_reason="end_turn", input_tokens=7, output_tokens=5)


@pytest.fixture
def store(tmp_path):
    s = Ledger(tmp_path / "seam.db")
    s.ensure_account("default", 1_000_000)
    return s


def admit(store, *, max_turns=3, skills=("skills/a.md",)):
    run = stub_run(skills=skills)
    pinned = repin(run.pinned, sandbox=PROFILE)
    return store.admit(pinned, Budget(max_tokens=500_000, max_turns=max_turns), prompt_bytes=28, instruction="go")


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=20)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(20)
        self.sock.connect(self._path)


def post(sandbox, key):
    """What the stub entry point does, minus the relay: one chat completion to the real proxy's Unix socket."""
    relay = sandbox.relays[-1]
    conn = _UnixConnection(str(relay.socket_dir / relay.socket_name))
    try:
        conn.request(
            "POST",
            "/v1/chat/completions",
            json.dumps({"model": "x", "messages": [{"role": "user", "content": "hi"}]}),
            {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        )
        return conn.getresponse().status
    finally:
        conn.close()


class Rig:
    """A worker on a FakeSandbox whose entry point is `script(rig, session, env)`; collects what the run left behind."""

    def __init__(self, store, tmp_path, script, *, adapter=None):
        self.store, self.script, self.adapter = store, script, adapter or StubModel()
        self.seen: dict = {}
        self.sandbox = FakeSandbox(self.handler)
        self.worker = Worker(LocalChannel(store), lambda p: self.adapter, worker_id="w1", sandbox=self.sandbox)

    def handler(self, argv, stdin):
        session = self.sandbox.sessions[-1]
        if argv[0] == "find":
            names = sorted(k for k in session.files if k.startswith("/workspace/out/"))
            return ExecResult(0, b"".join(n.encode() + b"\0" for n in names), b"")
        self.seen["argv"], self.seen["env"] = argv, dict(session.exec_envs[-1])
        self.seen["run_json"] = json.loads((session.mount / "run.json").read_text())
        self.seen["skill"] = (session.mount / "skills/skills/a.md").read_bytes()
        self.seen["mount"] = session.mount
        return self.script(self, session, self.seen["env"])

    def run(self):
        try:
            assert self.worker.run_once() is True
        finally:
            self.worker.close()


def events(store, run_id):
    return store.get(run_id).events


def test_harness_seam_worker_success_collects_outputs_and_revokes_the_key(store, tmp_path):
    def script(rig, session, env):
        rig.seen["status_during"] = post(rig.sandbox, env["OPENAI_API_KEY"])
        session.files["/workspace/out/output.md"] = b"the answer"
        return ExecResult(0, b"", b"")

    rig = Rig(store, tmp_path, script)
    run_id = admit(store)
    rig.run()
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("succeeded", "completed")
    seen = rig.seen
    assert seen["status_during"] == 200 and rig.adapter.calls == 1
    assert seen["argv"] == list(harnesses.get("stub").command)
    assert seen["env"]["OPENAI_BASE_URL"].endswith("/v1") and seen["env"]["MAEF_RUN_JSON"] == "/maef/run.json"
    assert seen["run_json"]["run_id"] == run_id and seen["skill"] == b"skill skills/a.md"
    # the proxy session recorded the call like the built-in loop does
    types = [e.type for e in detail.events]
    for expected in ("model.request", "usage.recorded", "harness.started", "harness.exited", "outputs.collected"):
        assert expected in types
    assert types.index("harness.started") < types.index("model.request") < types.index("harness.exited")
    assert types[-2:] == ["run.manifest", "task.succeeded"] or types[-1] == "task.succeeded"
    assert detail.tokens_used == 12
    manifest = next(e.payload for e in detail.events if e.type == "run.manifest")
    assert [a["name"] for a in manifest["artifacts"]] == ["run-manifest.json", "output.md"]
    assert "run.output" in types
    # cleanup: container removed, directory gone, key revoked
    session = rig.sandbox.sessions[0]
    assert session.torn_down and not seen["mount"].exists()
    assert (
        rig.sandbox.provisioned[0][2] == "model-proxy" and rig.sandbox.provisioned[0][0].image == harnesses.STUB_IMAGE
    )
    assert "sandbox.torn_down" in types
    # the key is nowhere in what the run recorded
    key = seen["env"]["OPENAI_API_KEY"]
    blob = json.dumps([e.payload for e in detail.events], default=str) + json.dumps(seen["run_json"])
    assert key not in blob and key not in json.dumps(session.execs)


def test_harness_seam_the_key_stops_working_when_the_run_ends(store, tmp_path):
    keys = []

    def script(rig, session, env):
        keys.append(env["OPENAI_API_KEY"])
        return ExecResult(0, b"", b"")

    rig = Rig(store, tmp_path, script)
    admit(store)
    proxy_host = rig.worker._model_proxy
    try:
        assert rig.worker.run_once() is True
        assert proxy_host.registry.find(keys[0]) is None
        assert post(rig.sandbox, keys[0]) == 401
    finally:
        rig.worker.close()


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (ExecResult(1, b"", b""), ("failed", "harness_failed")),
        (ExecResult(2, b"", b""), ("failed", "harness_error:2")),
        (ExecResult(-1, b"", b"", timed_out=True), ("failed", "duration_exhausted")),
    ],
)
def test_harness_seam_worker_failure_endings_still_clean_up(store, tmp_path, result, expected):
    rig = Rig(store, tmp_path, lambda rig, session, env: result)
    run_id = admit(store)
    rig.run()
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == expected
    assert rig.sandbox.sessions[0].torn_down and not rig.seen["mount"].exists()
    assert "sandbox.torn_down" in [e.type for e in detail.events]


def test_harness_seam_worker_cancel_ends_cancelled_and_cleans_up(store, tmp_path):
    def script(rig, session, env):
        store.request_cancel(run_id)
        post(rig.sandbox, env["OPENAI_API_KEY"])  # the report of its events tells the worker about the cancel
        return ExecResult(-1, b"", b"", cancelled=True)

    rig = Rig(store, tmp_path, script)
    run_id = admit(store)
    rig.run()
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("cancelled", "cancelled_by_user")
    assert rig.sandbox.sessions[0].torn_down and not rig.seen["mount"].exists()


def test_harness_seam_budget_refusal_by_the_proxy_ends_the_run_like_the_loop(store, tmp_path):
    codes = []

    def script(rig, session, env):
        codes.extend(post(rig.sandbox, env["OPENAI_API_KEY"]) for _ in range(2))
        return ExecResult(1, b"", b"")

    rig = Rig(store, tmp_path, script)
    run_id = admit(store, max_turns=1)
    rig.run()
    detail = store.get(run_id)
    assert codes == [200, 429] and rig.adapter.calls == 1
    assert (detail.status, detail.terminal_reason) == ("failed", "turns_exhausted")
    assert "model.refused" in [e.type for e in detail.events]


def test_harness_seam_unusable_runtime_rejects_before_any_container(store, tmp_path):
    def no_socket(app, path):
        raise OSError("no socket")

    sandbox = FakeSandbox()
    worker = Worker(
        LocalChannel(store),
        lambda p: StubModel(),
        worker_id="w1",
        sandbox=sandbox,
        model_proxy=ModelProxyHost(serve=no_socket),
    )
    run_id = admit(store)
    assert worker.run_once() is True
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("failed", "model_proxy_unavailable")
    assert sandbox.provisioned == []
    rootful = FakeSandbox(rootless=False)  # the shipped profiles need rootless: refused, nothing left behind
    worker = Worker(LocalChannel(store), lambda p: StubModel(), worker_id="w1", sandbox=rootful)
    run_id = admit(store)
    try:
        assert worker.run_once() is True
    finally:
        worker.close()
    assert store.get(run_id).terminal_reason == "sandbox_unavailable" and rootful.sessions == []


def test_harness_seam_the_proxy_socket_is_private_and_removed_on_close():
    host = ModelProxyHost()
    spec = host.ensure()
    path = spec.socket_dir / spec.socket_name
    try:
        assert stat.S_IMODE(os.stat(spec.socket_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_ISSOCK(os.stat(path).st_mode)
        assert host.ensure() == spec  # one proxy per worker
    finally:
        host.stop()
    assert not spec.socket_dir.exists()
    host.stop()  # idempotent


def test_harness_seam_a_maef_agent_never_touches_the_proxy_or_a_relay(store, tmp_path):
    d = definition()
    run_id = store.admit(d, Budget(max_tokens=500_000, max_turns=2), prompt_bytes=28, instruction="go")
    sandbox = FakeSandbox()
    worker = Worker(LocalChannel(store), lambda p: StubModel(), worker_id="w1", sandbox=sandbox)
    assert worker.run_once() is True and store.get(run_id).status == "succeeded"
    assert sandbox.relays == [] and worker._model_proxy._server is None and worker._model_proxy._dir is None
    assert threading.active_count() >= 1


# --- the OCI command lines (fake docker on PATH; no runtime is ever run) ---

from maef_api.sandbox import RELAY_SOCKET_DIR, ModelRelaySpec, SandboxUnavailable
from test_sandbox_cli import opt, opts, sandbox
from test_sandbox_cli import profile as cli_profile

DOCKER_NETWORK = """
case "$*" in
  *"network inspect"*Subnet*) echo "10.9.0.0/24";;
  *"network inspect"*Gateway*) echo "172.17.0.1";;
  logs*) echo '{"event": "ready"}';;
  inspect*) echo "10.9.0.2";;
esac
"""
RELAY = ModelRelaySpec(Path("/tmp/maef-proxy-test"))
SECRET_KEY = "run-key-do-not-leak"


def calls(tmp_path, name):
    """The fake CLI calls. Unlike test_sandbox_cli.calls, it survives an argument with newlines (the relay source)."""
    log = tmp_path / f"{name}.calls"
    data = log.read_bytes() if log.exists() else b""
    return [[a.decode() for a in rec.split(b"\0")] for rec in data.split(b"\0\n") if rec]


def runs(tmp_path, name):
    return [c for c in calls(tmp_path, name) if c[0] == "run"]


@pytest.fixture
def fakebin(tmp_path, monkeypatch):
    """PATH holds only the fake docker, so a real runtime on this machine is never found."""
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))


def rootful_docker(tmp_path, env=None):
    sb = sandbox(tmp_path, "docker", DOCKER_NETWORK, env=env)
    sb._info = {"runtime": "docker", "version": "27", "rootless": False}  # the fake answers `rootless` for the profile
    return sb


def test_harness_seam_model_proxy_network_is_an_internal_net_and_a_one_target_relay(tmp_path, fakebin):
    mount = tmp_path / "staged"
    mount.mkdir()
    sb = rootful_docker(tmp_path)
    session = sb.provision(
        cli_profile(require_rootless=False),
        "run-abc",
        network="model-proxy",
        model_relay=RELAY,
        readonly_mount=mount,
    )
    assert session.model_proxy_url == "http://10.9.0.2:8080/v1"
    relay, harness = runs(tmp_path, "docker")
    config = __import__("json").loads(opt(relay, "--env").removeprefix("MAEF_RELAY_CONFIG="))
    assert (config["target_unix"], config["client_cidrs"]) == (f"{RELAY_SOCKET_DIR}/proxy.sock", ["10.9.0.0/24"])
    assert "target_host" not in config
    assert opt(relay, "--mount") == f"type=bind,source={RELAY.socket_dir},target={RELAY_SOCKET_DIR},readonly"
    assert opt(relay, "--network").startswith("maef-model-") and "bridge" not in relay  # the internal network only
    assert opt(relay, "--user") == f"{os.getuid()}:{os.getgid()}" and "--publish" not in relay
    assert not any(RELAY_SOCKET_DIR in a for a in harness)  # the socket directory is not in the harness container
    net = opt(harness, "--network").removeprefix("--network=") if "--network" in harness else None
    network_flags = [a for a in harness if a.startswith("--network=")]
    assert network_flags and network_flags[0] != "--network=none" and net is None
    assert "--read-only" in harness and "--cap-drop=ALL" in harness
    assert not any(a.startswith(("HTTP_PROXY", "HTTPS_PROXY")) for a in opts(harness, "--env"))
    assert opt(harness, "--mount") == f"type=bind,source={mount},target=/maef,readonly"
    session.exec(["entry"], timeout=5, env={"OPENAI_API_KEY": SECRET_KEY})
    session.teardown()
    logged = calls(tmp_path, "docker")
    (exec_call,) = [c for c in logged if c[0] == "exec" and "entry" in c]
    assert exec_call[:6] == ["exec", "-i", "-w", "/workspace", "-e", "OPENAI_API_KEY"]
    assert not any(SECRET_KEY in a for c in logged for a in c)
    assert any(c[:3] == ["network", "rm", "-f"] for c in logged)


def test_harness_seam_a_failed_relay_start_leaves_no_network_behind(tmp_path, fakebin):
    sb = sandbox(tmp_path, "docker")  # the fake answers nothing: no subnet for the internal network
    sb._info = {"runtime": "docker", "version": "27", "rootless": False}
    with pytest.raises(SandboxUnavailable, match="model_network_failed"):
        sb.provision(
            cli_profile(require_rootless=False),
            "run-abc",
            network="model-proxy",
            model_relay=RELAY,
        )
    logged = calls(tmp_path, "docker")
    assert any(c[:3] == ["network", "rm", "-f"] for c in logged) and runs(tmp_path, "docker") == []


def test_harness_seam_model_proxy_needs_a_relay_target(tmp_path, fakebin):
    with pytest.raises(SandboxUnavailable, match="model_proxy_not_configured"):
        rootful_docker(tmp_path).provision(cli_profile(require_rootless=False), "r", network="model-proxy")
