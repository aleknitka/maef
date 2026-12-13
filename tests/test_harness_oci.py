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

from maef_api import harnesses
from maef_api.adapters.base import ModelResponse
from maef_api.artifacts import LocalArtifactStore
from maef_api.bench import trace
from maef_api.channel import LocalChannel
from maef_api.definitions import compute_definition_digest
from maef_api.ledger import Ledger
from maef_api.models import AgentDefinition, Budget
from maef_api.proxy import ProxyRegistry, make_proxy_app, serve_proxy_unix
from maef_api.registry import SandboxProfileRegistry
from maef_api.sandbox import RELAY_SOCKET_DIR, ModelRelaySpec, detect_sandbox
from maef_api.worker import Worker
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
    pinned = d.model_copy(
        update={"agent": agent, "sandbox": profile(), "definition_digest": compute_definition_digest(b"", {})}
    )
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


FRAMEWORKS = {"deepagents": harnesses.DEEPAGENTS_IMAGE, "strands": harnesses.STRANDS_IMAGE}


@pytest.fixture(scope="module", params=sorted(FRAMEWORKS))
def framework_image(request):
    image = FRAMEWORKS[request.param]
    had = _rt("image", "inspect", image).returncode == 0
    if not had:
        built = _rt(
            "build",
            "-q",
            "-t",
            image,
            "-f",
            str(ROOT / f"harnesses/{request.param}/Containerfile"),
            str(ROOT / f"harnesses/{request.param}"),
        )
        if built.returncode != 0:
            pytest.skip(f"could not build the {request.param} harness image (needs registry access once)")
    yield request.param, image
    if not had:
        _rt("rmi", "-f", image)


def test_external_harness_run_succeeds_end_to_end(tmp_path, framework_image, monkeypatch):
    harness, _image = framework_image
    monkeypatch.setenv("MAEF_RECORD_TRANSCRIPT", "1")
    store = Ledger(tmp_path / "oci.db")
    store.ensure_account("default", 1_000_000)
    d = definition()
    agent = AgentDefinition(**{**d.agent.model_dump(), "runtime": {**d.agent.runtime.model_dump(), "harness": harness}})
    pinned = d.model_copy(
        update={"agent": agent, "sandbox": profile(), "definition_digest": compute_definition_digest(b"", {})}
    )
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

    rows = trace.load(artifact("transcript.jsonl").decode("utf-8", errors="replace"))
    analysis = trace.analyse(rows)  # the TDD trace reads the proxy's transcript
    assert analysis["turns"] >= 1
    assert (
        sum(e.payload.get("total_tokens") or 0 for e in detail.events if e.type == "usage.recorded")
        == detail.tokens_used
    )
    recorded = json.loads(artifact("run-manifest.json"))["conditions"]["harness"]
    assert recorded["name"] == harness
    assert recorded["framework"] == {"deepagents": "deepagents", "strands": "strands-agents"}[harness]
    assert recorded["framework_version"].startswith({"deepagents": "0.7.49", "strands": "1.69.0"}[harness])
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
