"""First-run fixes (maef#525): lint after init, one port, worker error text, `maef doctor`, starter agent."""

import json
import logging
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from maef_api import client, doctor
from maef_api.channel import HttpChannel
from maef_api.cli import EXIT_OK, _next_steps
from maef_api.cli import main as cli_main
from maef_api.credentials import Secret
from maef_api.doctor import FAIL, OK, WARN, Probes, Result, run_doctor
from maef_api.leases import ChannelError
from maef_api.lint import lint_experiments
from maef_api.worker import Worker, channel_hint
from test_experiment_spec import BASE, make_project

REPO = Path(__file__).resolve().parents[1]


# --- 1. lint right after init ---


def _spec_with_missing_profile(tmp_path):
    project = make_project(
        tmp_path, extra_variants=False
    )  # has model-profiles/ with local-default only, like `maef init`
    (project / "experiments").mkdir()
    data = dict(BASE, arms={"low": {"agent": "tdd-engineer@low"}, "medium": {"agent": "tdd-engineer@medium"}})
    (project / "experiments" / "x.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    return project


def test_lint_warns_about_a_missing_model_profile_and_names_the_fix(tmp_path):
    project = _spec_with_missing_profile(tmp_path)
    findings = lint_experiments(project)
    assert findings and {f.severity for f in findings} == {"warning"}
    assert "Model profile not found" in findings[0].message
    assert "examples/model-profiles/openrouter.yaml" in findings[0].message
    assert "maef init --backend openrouter" in findings[0].message


def test_lint_strict_makes_a_missing_model_profile_an_error(tmp_path):
    findings = lint_experiments(_spec_with_missing_profile(tmp_path), strict=True)
    assert findings and {f.severity for f in findings} == {"error"}


def test_cli_lint_exit_code_follows_strict(tmp_path, monkeypatch, capsys):
    project = _spec_with_missing_profile(tmp_path)
    monkeypatch.setenv("MAEF_HOME", str(project))
    monkeypatch.chdir(project)
    assert cli_main(["lint", str(project)]) == EXIT_OK
    assert "x.yaml: warning: arms.low.agent: Model profile not found" in capsys.readouterr().out
    assert cli_main(["lint", "--strict", str(project)]) == 1


def test_a_real_error_in_a_spec_stays_an_error(tmp_path):
    project = make_project(tmp_path)
    (project / "experiments").mkdir()
    (project / "experiments" / "x.yaml").write_text(yaml.safe_dump(dict(BASE, repeats=0), sort_keys=False))
    assert {f.severity for f in lint_experiments(project)} == {"error"}


# --- 8. examples use the dev split ---


@pytest.mark.parametrize("name", ["reasoning-effort", "reasoning-effort-pilot", "skill-ablation"])
def test_default_examples_run_on_the_dev_split(name):
    data = yaml.safe_load((REPO / "experiments" / "examples" / f"{name}.yaml").read_text())
    assert data["split"] == "dev"


# --- 2. one port ---


def test_one_default_port_everywhere():
    assert client.DEFAULT_URL == "http://127.0.0.1:8765"
    makefile = (REPO / "Makefile").read_text()
    assert "PORT ?= 8765" in makefile and "--port $(PORT)" in makefile
    assert "8000" not in makefile
    assert "default=8765" in (REPO / "apps" / "api" / "maef_api" / "cli.py").read_text()
    assert "8765" in (REPO / "apps" / "tui" / "src" / "api.ts").read_text()
    assert "8765" in (REPO / "apps" / "studio" / "vite.config.ts").read_text()


def test_init_next_steps_match_the_docs():
    checkout = _next_steps(checkout=True)
    installed = _next_steps(checkout=False)
    readme = (REPO / "README.md").read_text()
    manual = (REPO / "docs" / "MANUAL.md").read_text()
    for line in ("MAEF_EXECUTION_ENABLED=1 MAEF_ALLOW_DIRTY=1 make api", "make worker"):
        assert line in checkout and line in readme and line in manual
    assert "MAEF_EXECUTION_ENABLED=1 maef api" in installed and "MAEF_EXECUTION_ENABLED=1 maef api" in readme
    assert "uv run maef run hello" in checkout and "maef run hello" in readme and "maef run hello" in manual


# --- 7. starter agent ---


def test_hello_agent_needs_no_container_and_no_mcp():
    data = yaml.safe_load((REPO / "agents" / "hello" / "agent.yaml").read_text())
    assert data["id"] == "hello" and data["mcp_servers"] == []
    assert set(data["tools"]) <= {"current_time"}  # no run_command: nothing runs in a container
    assert cli_main(["lint", str(REPO / "agents" / "hello")]) == EXIT_OK


# --- 3. worker errors ---


class _Stub(BaseHTTPRequestHandler):
    status = 404

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.send_response(type(self).status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def stub_server():
    handler = type("H", (_Stub,), {})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, handler, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.mark.parametrize("status", [404, 401])
def test_http_channel_error_names_the_url_and_status_but_not_the_credential(stub_server, status):
    _, handler, url = stub_server
    handler.status = status
    channel = HttpChannel(url, Secret("maefw_SECRET-VALUE"))
    with pytest.raises(ChannelError) as caught:
        channel.claim("w1")
    assert caught.value.status == status and caught.value.url == f"{url}/api/v1/worker/claim"
    assert f"HTTP {status}" in str(caught.value) and url in str(caught.value)
    assert "SECRET" not in str(caught.value)


def test_http_channel_connection_error_names_the_url():
    channel = HttpChannel("http://127.0.0.1:9", Secret("maefw_x"), timeout=2)
    with pytest.raises(ChannelError) as caught:
        channel.claim("w1")
    assert caught.value.status is None and "127.0.0.1:9" in str(caught.value)


def test_hints_cover_the_likely_causes():
    assert "MAEF_WORKER_CREDENTIAL" in channel_hint(ChannelError("x", status=401))
    assert "MAEF_API_URL" in channel_hint(ChannelError("x", status=404))
    assert "make api" in channel_hint(ChannelError("x"))


@pytest.mark.parametrize("status", [404, 401])
def test_worker_logs_url_and_status_and_backs_off_without_exiting(stub_server, status, caplog):
    _, handler, url = stub_server
    handler.status = status
    worker = Worker(HttpChannel(url, Secret("maefw_SECRET-VALUE")), lambda profile: None, worker_id="w1")
    stop = threading.Event()
    waits: list[float] = []
    real_wait = stop.wait

    def wait(delay):
        waits.append(delay)
        if len(waits) >= 4:
            stop.set()
        return real_wait(0)

    stop.wait = wait  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        worker.serve(stop, poll_seconds=2)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert f"HTTP {status}" in text and url in text and "SECRET" not in text
    assert waits == [2.0, 4.0, 8.0, 16.0]  # exponential; the loop kept going
    assert text.count(f"HTTP {status}") == 1  # logged once while the failure does not change


def test_backoff_is_capped(stub_server):
    _, handler, url = stub_server
    handler.status = 404
    worker = Worker(HttpChannel(url, Secret("maefw_x")), lambda profile: None, worker_id="w1")
    stop = threading.Event()
    waits: list[float] = []

    def wait(delay):
        waits.append(delay)
        if len(waits) >= 8:
            stop.set()

    stop.wait = wait  # type: ignore[method-assign]
    worker.serve(stop, poll_seconds=20)
    assert max(waits) == 60.0


# --- 4. doctor ---


def fake_probes(*, http=None, run=None, tools=("uv", "git", "podman"), python=(3, 12)):
    return Probes(
        http_get=http or (lambda url, timeout: (None, "")),
        run=run or (lambda argv, timeout: Result(0)),
        which=lambda name: f"/usr/bin/{name}" if name in tools else None,
        python_version=python,
    )


@pytest.fixture
def initialised(tmp_path, monkeypatch):
    root = make_project(tmp_path)
    (root / "artifacts").mkdir()
    (root / "runs").mkdir()
    (root / "runs" / "maef.db").write_bytes(b"")
    (root / "model-profiles" / "local-default.yaml").write_text(
        (REPO / "examples" / "model-profiles" / "ollama.yaml").read_text().replace("ollama-qwen3-8b", "local-default")
    )
    monkeypatch.setenv("MAEF_HOME", str(root))
    for name in ("MAEF_DB", "MAEF_ARTIFACTS_DIR", "MAEF_ARTIFACTS_URL", "MAEF_OCI_RUNTIME", "MAEF_API_URL"):
        monkeypatch.delenv(name, raising=False)
    return root


def by_name(checks):
    return {c.name: c for c in checks}


def test_doctor_all_good(initialised):
    def http(url, timeout):
        if url.endswith("/models"):
            return 200, "{}"
        return 200, json.dumps({"status": "ok", "execution_enabled": True, "auth_required": True})

    env = {"MAEF_API_TOKEN": "t", "MAEF_WORKER_CREDENTIAL": "w", "MAEF_HOME": str(initialised)}
    checks = by_name(run_doctor(env=env, probes=fake_probes(http=http)))
    assert {c.status for c in checks.values()} == {OK}
    assert "not tested" in checks["container runtime"].detail
    assert doctor.exit_code(list(checks.values())) == 0


def test_doctor_uninitialised_project_fails_with_the_fix(tmp_path, monkeypatch):
    monkeypatch.setenv("MAEF_HOME", str(tmp_path))
    for name in ("MAEF_DB", "MAEF_ARTIFACTS_DIR", "MAEF_ARTIFACTS_URL"):
        monkeypatch.delenv(name, raising=False)
    checks = run_doctor(env={}, probes=fake_probes())
    named = by_name(checks)
    assert named["model profile"].status == FAIL and "maef init" in named["model profile"].fix
    assert named["database"].status == FAIL
    assert doctor.exit_code(checks) == 1


def test_doctor_old_python_and_missing_uv(initialised):
    named = by_name(run_doctor(env={}, probes=fake_probes(python=(3, 11), tools=("git",))))
    assert named["python"].status == FAIL and named["uv"].status == WARN


def test_doctor_calls_only_loopback_model_servers_by_default(initialised):
    path = initialised / "model-profiles" / "local-default.yaml"
    path.write_text(path.read_text().replace("http://localhost:11434/v1", "https://api.example.test/v1"))
    called = []
    run_doctor(env={}, probes=fake_probes(http=lambda url, timeout: called.append(url) or (None, "")))
    assert not any("example.test" in u for u in called)
    named = by_name(run_doctor(env={}, probes=fake_probes()))
    assert named["model server"].status == WARN and "--remote" in named["model server"].fix
    run_doctor(remote=True, env={}, probes=fake_probes(http=lambda url, timeout: called.append(url) or (200, "")))
    assert any(u == "https://api.example.test/v1/models" for u in called)


def test_doctor_model_server_down_uses_a_3s_timeout(initialised):
    seen = []
    named = by_name(run_doctor(env={}, probes=fake_probes(http=lambda u, t: seen.append(t) or (None, ""))))
    assert named["model server"].status == FAIL and "ollama serve" in named["model server"].fix
    assert 3.0 in seen


def test_doctor_does_not_run_containers_without_the_flag(initialised):
    ran = []
    run_doctor(env={}, probes=fake_probes(run=lambda argv, timeout: ran.append(argv) or Result(0)))
    assert ran == []


def test_doctor_container_checks(initialised):
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        if "info" in argv:
            return Result(0, "true\n")
        return Result(0)

    named = by_name(run_doctor(containers=True, env={}, probes=fake_probes(run=run)))
    assert named["container runtime"].status == OK and named["rootless"].status == OK
    assert named["container run"].status == OK and named["container network"].status == OK
    assert ["podman", "version"] in calls
    assert any(a[:3] == ["podman", "run", "--rm"] and "busybox" in " ".join(a) for a in calls)


def test_doctor_detects_podman_missing_nft(initialised):
    def run(argv, timeout):
        if "bridge" in argv:
            return Result(126, "", "Error: netavark: nftables error: nft did not return successfully: No such file")
        return Result(0, "true\n")

    named = by_name(run_doctor(containers=True, env={}, probes=fake_probes(run=run)))
    assert named["container network"].status == FAIL
    assert "install nftables" in named["container network"].fix


def test_doctor_rootful_runtime_fails_when_the_profile_requires_rootless(initialised):
    run = lambda argv, timeout: Result(0, "false\n") if "info" in argv else Result(0)  # noqa: E731
    named = by_name(run_doctor(containers=True, env={}, probes=fake_probes(run=run)))
    assert named["rootless"].status == FAIL


def test_doctor_no_runtime_is_a_warning(initialised):
    named = by_name(run_doctor(env={}, probes=fake_probes(tools=("uv", "git"))))
    assert named["container runtime"].status == WARN and "hello" in named["container runtime"].fix


def test_doctor_api_port_states(initialised):
    free = by_name(run_doctor(env={}, probes=fake_probes()))["api port"]
    assert free.status == OK and "free" in free.detail
    health = json.dumps({"status": "ok", "execution_enabled": False, "auth_required": True})
    mine = by_name(run_doctor(env={}, probes=fake_probes(http=lambda u, t: (200, health))))["api port"]
    assert mine.status == WARN and "MAEF_EXECUTION_ENABLED" in mine.fix
    other = by_name(run_doctor(env={}, probes=fake_probes(http=lambda u, t: (404, ""))))["api port"]
    assert other.status == FAIL and "PORT=" in other.fix


def test_doctor_never_prints_token_values(initialised, capsys):
    env = {"MAEF_API_TOKEN": "maef_SECRETVALUE", "MAEF_WORKER_CREDENTIAL": "maefw_SECRETVALUE"}
    checks = run_doctor(env=env, probes=fake_probes())
    assert "SECRETVALUE" not in doctor.render(checks) + doctor.to_json(checks)


def test_doctor_cli_json_and_exit_code(initialised, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "Probes", lambda: fake_probes())
    code = cli_main(["doctor", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == (0 if payload["ok"] else 1)
    assert {"name", "status", "detail", "fix"} <= set(payload["checks"][0])
    assert re.fullmatch(r"OK|WARN|FAIL", payload["checks"][0]["status"])


# --- 6. mcp_unavailable keeps its ending code but names the cause ---


def test_run_failure_hint_points_at_doctor(capsys):
    from maef_api.cli import _run_failed

    _run_failed({"status": "failed", "terminal_reason": "mcp_unavailable:fetch"})
    err = capsys.readouterr().err
    assert "mcp_unavailable:fetch" in err and "maef doctor --containers" in err
    _run_failed({"status": "failed", "terminal_reason": "budget_exhausted"})
    assert "doctor" not in capsys.readouterr().err
