"""The stub harness on a real container runtime (H.2): `runtime.harness: stub` end to end with a fake model.

Run with `make test-oci`. Builds `harnesses/stub/Containerfile` (needs the pinned python image once) and removes it
afterwards unless it was already there. The agent's sandbox profile is the shipped `restricted-local`, which needs a
rootless runtime; like tests/test_sandbox_oci.py, a rootful runtime gets a copy of the profile with `require_rootless`
off (the shipped file and the worker's check are untouched). Nothing here calls a real model.
"""

import json
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest
import yaml

from helpers import repin
from maef_api import harnesses
from maef_api.adapters.base import ModelResponse, ToolCall
from maef_api.artifacts import LocalArtifactStore
from maef_api.bench import trace
from maef_api.channel import LocalChannel
from maef_api.ledger import Ledger
from maef_api.mcp import ADMISSION_ALLOWANCE_BYTES
from maef_api.models import AgentDefinition, Budget, McpServerManifest
from maef_api.proxy import ProxyRegistry, make_proxy_app, serve_proxy_unix
from maef_api.registry import SandboxProfileRegistry
from maef_api.sandbox import EGRESS_PROXY_IMAGE, RELAY_SOCKET_DIR, ModelRelaySpec, detect_sandbox
from maef_api.worker import Worker
from test_mcp import mcp_pinned
from test_run_execution import definition

SANDBOX = detect_sandbox()
pytestmark = [pytest.mark.oci, pytest.mark.skipif(SANDBOX is None, reason="no podman or docker runtime found")]
ROOT = Path(__file__).resolve().parents[1]
ANSWER = "hello from the fake model"


def _rt(*args):
    return subprocess.run([SANDBOX.runtime, *args], capture_output=True, text=True, check=False)


def _labelled(run_id):
    out = []
    for kind in (["ps", "-a", "-q"], ["network", "ls", "-q"]):
        out += _rt(*kind, "--filter", f"label=maef.run={run_id}").stdout.split()
    return out


@pytest.fixture(scope="module")
def stub_image():
    had = _rt("image", "inspect", harnesses.STUB_IMAGE).returncode == 0
    if not had:
        built = _rt(
            "build",
            "-q",
            "-t",
            harnesses.STUB_IMAGE,
            "-f",
            str(ROOT / "harnesses/stub/Containerfile"),
            str(ROOT / "harnesses/stub"),
        )
        if built.returncode != 0:
            pytest.skip("could not build the stub harness image (the pinned python image needs registry access once)")
    yield harnesses.STUB_IMAGE
    if not had:
        _rt("rmi", "-f", harnesses.STUB_IMAGE)


@pytest.fixture(autouse=True)
def allow_unpinned(monkeypatch):
    monkeypatch.setenv("MAEF_ALLOW_UNPINNED_IMAGES", "1")  # the stub image is built locally, not pinned by digest


def profile():
    p = SandboxProfileRegistry().get_profile("restricted-local")
    return p if SANDBOX.info()["rootless"] else p.model_copy(update={"require_rootless": False})


class FakeModel:
    def converse(self, **kw):
        return ModelResponse(text=ANSWER, tool_calls=(), stop_reason="end_turn", input_tokens=11, output_tokens=6)


def test_stub_harness_run_succeeds_end_to_end(tmp_path, stub_image):
    store = Ledger(tmp_path / "oci.db")
    store.ensure_account("default", 1_000_000)
    d = definition()
    agent = AgentDefinition(**{**d.agent.model_dump(), "runtime": {**d.agent.runtime.model_dump(), "harness": "stub"}})
    pinned = repin(d, agent, sandbox=profile())
    run_id = store.admit(pinned, Budget(max_tokens=500_000, max_turns=3), prompt_bytes=28, instruction="say hello")
    channel = LocalChannel(store, artifacts=LocalArtifactStore(tmp_path / "blobs"))
    worker = Worker(channel, lambda p: FakeModel(), worker_id="w1", sandbox=SANDBOX)
    try:
        assert worker.run_once() is True
    finally:
        worker.close()
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("succeeded", "completed"), [e.type for e in detail.events]
    types = [e.type for e in detail.events]
    assert {"harness.started", "model.request", "usage.recorded", "harness.exited", "outputs.collected"} <= set(types)
    exited = next(e.payload for e in detail.events if e.type == "harness.exited")
    assert exited["exit_code"] == 0
    output = next(e.payload for e in detail.events if e.type == "run.output")
    assert output["name"] == "output.md" and channel.artifacts.read(output["digest"]).decode() == ANSWER
    assert detail.tokens_used == 17
    assert _labelled(run_id) == []  # the harness container, the relay and the network are all gone


def _mounts(name):
    return json.loads(_rt("inspect", "--format", "{{json .Mounts}}", name).stdout or "[]")


FRAMEWORKS = {
    "deepagents": harnesses.DEEPAGENTS_IMAGE,
    "strands": harnesses.STRANDS_IMAGE,
    "claude-code": harnesses.CLAUDE_CODE_IMAGE,
    "codex": harnesses.CODEX_IMAGE,
}


def _ensure_image(harness, image):
    """Build the framework's image when it is missing; returns whether this call built it (so the caller removes it)."""
    if _rt("image", "inspect", image).returncode == 0:
        return False
    built = _rt(
        "build",
        "-q",
        "-t",
        image,
        "-f",
        str(ROOT / f"harnesses/{harness}/Containerfile"),
        str(ROOT / f"harnesses/{harness}"),
    )
    if built.returncode != 0:
        pytest.skip(f"could not build the {harness} harness image (needs registry access once)")
    return True


@pytest.fixture(scope="module", params=sorted(FRAMEWORKS))
def framework_image(request):
    image = FRAMEWORKS[request.param]
    built = _ensure_image(request.param, image)
    yield request.param, image
    if built:
        _rt("rmi", "-f", image)


@pytest.fixture(scope="module")
def both_framework_images():
    built = [(name, image) for name, image in sorted(FRAMEWORKS.items()) if _ensure_image(name, image)]
    yield FRAMEWORKS
    for _name, image in built:
        _rt("rmi", "-f", image)


def test_external_harness_run_succeeds_end_to_end(tmp_path, framework_image, monkeypatch):
    harness, _image = framework_image
    monkeypatch.setenv("MAEF_RECORD_TRANSCRIPT", "1")
    store = Ledger(tmp_path / "oci.db")
    store.ensure_account("default", 1_000_000)
    d = definition()
    agent = AgentDefinition(**{**d.agent.model_dump(), "runtime": {**d.agent.runtime.model_dump(), "harness": harness}})
    pinned = repin(d, agent, sandbox=profile())
    run_id = store.admit(pinned, Budget(max_tokens=500_000, max_turns=10), prompt_bytes=28, instruction="say hello")
    channel = LocalChannel(store, artifacts=LocalArtifactStore(tmp_path / "blobs"))
    worker = Worker(channel, lambda p: FakeModel(), worker_id="w1", sandbox=SANDBOX)
    try:
        assert worker.run_once() is True
    finally:
        worker.close()
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("succeeded", "completed"), [e.type for e in detail.events]

    def artifact(name):
        return channel.artifacts.read(
            next(
                e.payload["digest"] for e in detail.events if e.type == "artifact.stored" and e.payload["name"] == name
            )
        )

    if harness == "codex":  # the injected config is kept as an artifact and holds the proxy wiring but no key
        config = artifact("codex-config.toml").decode()
        assert 'wire_api = "responses"' in config and 'env_key = "OPENAI_API_KEY"' in config
        assert "sk-" not in config and "maef-run" not in config
    assert any(e.type == "model.request" for e in detail.events)
    rows = trace.load(artifact("transcript.jsonl").decode("utf-8", errors="replace"))
    analysis = trace.analyse(rows)  # the TDD trace reads the proxy's transcript
    assert analysis["turns"] >= 1
    assert (
        sum(e.payload.get("total_tokens") or 0 for e in detail.events if e.type == "usage.recorded")
        == detail.tokens_used
    )
    recorded = json.loads(artifact("run-manifest.json"))["conditions"]["harness"]
    assert recorded["name"] == harness
    assert (
        recorded["framework"]
        == {
            "deepagents": "deepagents",
            "strands": "strands-agents",
            "claude-code": "claude-code",
            "codex": "codex",
        }[harness]
    )
    assert recorded["framework_version"].startswith(
        {"deepagents": "0.7.49", "strands": "1.69.0", "claude-code": "2.1.346", "codex": "0.177.4"}[harness]
    )
    assert _labelled(run_id) == []  # the harness container, the relay and the network are all gone


def test_relay_reaches_the_proxy_socket_and_only_the_relay_has_the_socket_directory(tmp_path, stub_image):
    directory = Path(tempfile.mkdtemp(prefix="maef-proxy-"))
    directory.chmod(0o700)
    server = serve_proxy_unix(make_proxy_app(ProxyRegistry()), str(directory / "proxy.sock"))
    run_id = uuid.uuid4().hex
    image = profile().model_copy(update={"image": stub_image})
    session = SANDBOX.provision(image, run_id, network="model-proxy", model_relay=ModelRelaySpec(directory))
    try:
        base = session.model_proxy_url

        def fetch(url):
            return session.exec(["wget", "-T", "5", "-q", "-S", "-O", "-", url], timeout=30)

        assert "401" in fetch(f"{base}/models").stderr.decode()  # relay -> socket -> proxy answers: no run key
        assert fetch("http://1.1.1.1").exit_code != 0  # no other route
        assert session.exec(["touch", "/etc/x"], timeout=10).exit_code != 0  # read-only root
        assert session.exec(["ls", RELAY_SOCKET_DIR], timeout=10).exit_code != 0  # the socket is not in the harness
        names = _rt("ps", "-a", "--filter", f"label=maef.run={run_id}", "--format", "{{.Names}}").stdout.split()
        relay = next(n for n in names if "relay" in n)
        harness = next(n for n in names if "relay" not in n)
        socket_mounts = [m for m in _mounts(relay) if m["Destination"] == RELAY_SOCKET_DIR]
        assert len(socket_mounts) == 1 and socket_mounts[0]["RW"] is False  # read-only in the relay
        assert all(
            m["Destination"] != RELAY_SOCKET_DIR and str(directory) not in m.get("Source", "") for m in _mounts(harness)
        )
        assert [m["Destination"] for m in _mounts(harness)] == []  # no mount at all unless run files are staged
        assert directory.stat().st_mode & 0o777 == 0o700
    finally:
        session.teardown()
        server.stop()
        shutil.rmtree(directory, ignore_errors=True)
    assert _labelled(run_id) == []


# --- H.5: the run's MCP servers, reached through the worker, behind the same egress proxy as the built-in loop ---

# A minimal stdio MCP server: `echo` returns its text; `fetch` opens a URL through the container's proxy settings
# (HTTPS_PROXY is set on an allowlist network) and reports the failure class. Kept under the 1 KiB argument cap.
LAB_SERVER = (
    "import json,sys,urllib.request as u\n"
    "T=[{'name':n,'description':n,'inputSchema':{'type':'object','properties':{'text':{'type':'string'},"
    "'url':{'type':'string'}}}} for n in('echo','fetch')]\n"
    "for l in sys.stdin:\n"
    " m=json.loads(l)\n"
    " if 'id' not in m:continue\n"
    " k,p=m['method'],m.get('params',{});r={}\n"
    " if k=='initialize':r={'protocolVersion':p['protocolVersion'],'capabilities':{'tools':{}},"
    "'serverInfo':{'name':'lab','version':'1'}}\n"
    " elif k=='tools/list':r={'tools':T}\n"
    " elif k=='tools/call':\n"
    "  a=p['arguments']\n"
    "  try:s='echo:'+a['text'] if p['name']=='echo' else u.urlopen(a['url'],timeout=10).read(100).decode()\n"
    "  except Exception as e:s='blocked:'+type(e).__name__\n"
    "  r={'content':[{'type':'text','text':s}]}\n"
    " print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':r}),flush=True)\n"
)
BLOCKED_HOST = "evil.example.test"


class McpScriptedModel:
    """Calls the MCP `echo` tool, then `fetch` on a host outside the allowlist, then answers."""

    def __init__(self):
        self.calls = 0

    def converse(self, **kw):
        self.calls += 1
        if self.calls == 1:
            call = ToolCall("c1", "mcp__lab__echo", {"text": "hi"})
        elif self.calls == 2:
            call = ToolCall("c2", "mcp__lab__fetch", {"url": f"https://{BLOCKED_HOST}/"})
        else:
            return ModelResponse(text=ANSWER, tool_calls=(), stop_reason="end_turn", input_tokens=11, output_tokens=6)
        return ModelResponse(text="", tool_calls=(call,), stop_reason="tool_use", input_tokens=11, output_tokens=6)


def test_external_harness_uses_the_mcp_container_and_the_egress_proxy_blocks_an_off_list_fetch(
    tmp_path, framework_image, monkeypatch
):
    harness, _image = framework_image
    if not harnesses.get(harness).supports_mcp:
        pytest.skip(f"{harness} does not use MCP servers yet")
    monkeypatch.setenv("MAEF_RECORD_TRANSCRIPT", "1")
    manifest = McpServerManifest(
        schema_version="maef.dev/v1alpha1",
        id="lab",
        version="1",
        transport="stdio",
        image=EGRESS_PROXY_IMAGE,
        command=["python", "-u", "-c", LAB_SERVER],
        network="allowlist",
        allowed_hosts=["docs.python.org"],
        permission="read-only",
    )
    store = Ledger(tmp_path / "oci.db")
    store.ensure_account("default", 1_000_000)
    base = mcp_pinned(manifest)
    agent = AgentDefinition(
        **{**base.agent.model_dump(), "runtime": {**base.agent.runtime.model_dump(), "harness": harness}}
    )
    pinned = repin(base, agent, sandbox=profile())
    run_id = store.admit(
        pinned,
        Budget(max_tokens=500_000, max_turns=10),
        prompt_bytes=28 + ADMISSION_ALLOWANCE_BYTES,
        instruction="fetch things",
    )
    channel = LocalChannel(store, artifacts=LocalArtifactStore(tmp_path / "blobs"))
    model = McpScriptedModel()
    worker = Worker(channel, lambda p: model, worker_id="w1", sandbox=SANDBOX)
    try:
        assert worker.run_once() is True
    finally:
        worker.close()
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("succeeded", "completed"), [e.type for e in detail.events]
    types = [e.type for e in detail.events]
    tool_events = [
        (e.type, e.payload["name"], e.payload["server"]) for e in detail.events if e.type.startswith("tool.")
    ]
    assert tool_events == [
        ("tool.call", "mcp__lab__echo", "lab"),
        ("tool.result", "mcp__lab__echo", "lab"),
        ("tool.call", "mcp__lab__fetch", "lab"),
        ("tool.result", "mcp__lab__fetch", "lab"),
    ]
    assert types.index("mcp.started") < types.index("harness.started") < types.index("tool.call")
    # the blocked fetch: recorded as the same egress summary the built-in loop records, naming the host (and only that)
    summary = next(e.payload for e in detail.events if e.type == "egress.summary")
    assert summary["server"] == "lab" and summary["hosts"][BLOCKED_HOST] == {"deny": 1}
    assert summary["decisions"].get("allow", 0) == 0

    digest = next(
        e.payload["digest"]
        for e in detail.events
        if e.type == "artifact.stored" and e.payload["name"] == "transcript.jsonl"
    )
    rows = trace.load(channel.artifacts.read(digest).decode("utf-8", errors="replace"))
    tools = {r["name"]: r for r in rows if r.get("type") == "tool"}
    assert tools["mcp__lab__echo"]["content"] == "echo:hi" and tools["mcp__lab__echo"]["is_error"] is False
    assert tools["mcp__lab__fetch"]["content"].startswith("blocked:")
    assert _labelled(run_id) == [] and not [
        n for n in _rt("ps", "-a", "--format", "{{.Names}}").stdout.split() if run_id[:12] in n
    ]


def _git_project(tmp_path):
    """A clean, committed copy of the project the harness-comparison pilot names: the repo's agents and sandbox
    profiles, the paid-run model profile (nothing is sent to it; the fake model answers), and the pilot spec cut to
    one noise level. The agent keeps only `read_agent_file` (the fake model calls no tool)."""
    from test_experiment_spec import make_project

    root = make_project(tmp_path, extra_variants=False)
    shutil.copy(ROOT / "examples/model-profiles/openrouter-harness.yaml", root / "model-profiles")
    agent = root / "agents/tdd-engineer/agent.yaml"
    data = yaml.safe_load(agent.read_text())
    data["tools"] = ["read_agent_file"]
    agent.write_text(yaml.safe_dump(data, sort_keys=False))
    if not SANDBOX.info()["rootless"]:  # as profile(): a rootful runtime needs a copy with the check off
        sandbox = root / "sandbox-profiles/python-sandbox.yaml"
        sandbox.write_text(sandbox.read_text().replace("require_rootless: true", "require_rootless: false"))
    spec = yaml.safe_load((ROOT / "experiments/examples/harness-comparison-pilot.yaml").read_text())
    spec["task"]["noise_levels"] = [0]
    spec_path = root / "pilot.yaml"
    spec_path.write_text(yaml.safe_dump(spec, sort_keys=False))
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "p"]):
        subprocess.run([*git, *args], cwd=root, check=True, capture_output=True)
    return root, spec_path


def test_harness_comparison_pilot_runs_all_three_harnesses_on_the_fake_model(
    tmp_path, both_framework_images, monkeypatch
):
    """The committed pilot spec (one seed, one repeat, noise 0) on the fake model through maef, deepagents and strands.

    One FakeModel script serves all three arms: every harness reaches the model through the same `ModelAdapter`
    (the built-in loop directly, the external ones through the proxy), so no per-harness script is needed and the
    model's answers are identical by construction. All arms must finish, the manifests must agree on everything but
    the harness, and each run must produce the same metric rows."""
    from maef_api.experiments import differing_factors, inspect_spec, project_definitions
    from maef_api.scoring.service import score_and_store

    monkeypatch.setenv("MAEF_RECORD_TRANSCRIPT", "1")
    root, spec_path = _git_project(tmp_path)
    definitions = project_definitions(root)
    checked = inspect_spec(yaml.safe_load(spec_path.read_text()), definitions)
    assert checked.ok, checked.errors
    assert differing_factors(checked.arms) == ["harness"]
    spec = checked.spec
    store = Ledger(tmp_path / "oci.db")
    store.ensure_account("default", 5_000_000)
    channel = LocalChannel(store, artifacts=LocalArtifactStore(tmp_path / "blobs"))
    worker = Worker(channel, lambda p: FakeModel(), worker_id="w1", sandbox=SANDBOX)
    run_ids = {}
    try:
        for name, arm in spec.arms.items():
            pinned = definitions.resolve(arm.agent, overrides=arm.overrides)
            assert not pinned.dirty
            budget = Budget(max_tokens=200_000, max_turns=10)
            run_ids[name] = store.admit(pinned, budget, prompt_bytes=28, instruction="say hello")
            assert worker.run_once() is True
    finally:
        worker.close()

    conditions, rows = {}, {}
    for name, run_id in run_ids.items():
        detail = store.get(run_id)
        assert (detail.status, detail.terminal_reason) == ("succeeded", "completed"), (
            name,
            [e.type for e in detail.events],
        )
        digest = next(
            e.payload["digest"]
            for e in detail.events
            if e.type == "artifact.stored" and e.payload["name"] == "run-manifest.json"
        )
        conditions[name] = json.loads(channel.artifacts.read(digest))["conditions"]
        rows[name] = {r.metric: r for r in score_and_store(store, channel.artifacts, run_id, spec.metrics)}
        assert _labelled(run_id) == []
    assert {c["harness"]["name"] for c in conditions.values()} == {"maef", "deepagents", "strands"}

    def without_harness(c):
        return {k: v for k, v in c.items() if k not in ("harness", "agent")}  # the agent digest includes the overlay

    first = without_harness(conditions["maef"])
    for name in ("deepagents", "strands"):
        assert without_harness(conditions[name]) == first, name
    assert {name: set(r) for name, r in rows.items()} == {name: set(spec.metrics) for name in run_ids}
    for name, r in rows.items():  # the same fake answers give the same token count and turns in every harness
        assert r["tokens_total"].value == rows["maef"]["tokens_total"].value == 17, name
        assert r["turns"].value == rows["maef"]["turns"].value, name
