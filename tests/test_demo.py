"""`maef demo`: the offline two-arm experiment (U.2). The default run is slow (about 20 s), so it runs once."""

import io
import json
import os
import socket
import tempfile
from pathlib import Path

import pytest

from maef_api import demo
from maef_api.adapters.base import Message
from maef_api.adapters.demo import DEMO_SKILL_MARKER, DemoAdapter
from maef_api.credentials import Credentials
from maef_api.experiments import load_spec_file, project_definitions
from maef_api.ledger import Ledger
from maef_api.models import ModelEndpointProfile, RunRequest
from maef_api.runs import Runs, UnsupportedDialect
from maef_api.worker import NoAdapterForDialect, default_adapter_factory

SENTINELS = {
    "OPENAI_API_KEY": "sk-demo-sentinel-openai",
    "OPENROUTER_API_KEY": "sk-demo-sentinel-openrouter",
    "ANTHROPIC_API_KEY": "sk-demo-sentinel-anthropic",
    "MAEF_API_TOKEN": "maef_sentinel_token_from_user_shell",
}


def run(**kw):
    out, err = io.StringIO(), io.StringIO()
    code = demo.run_demo(out=out, err=err, **kw)
    return code, out.getvalue(), err.getvalue()


def grep_tree(root: Path, needles) -> list[str]:
    found = []
    for path in root.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            found += [f"{path}: {n}" for n in needles if n.encode() in data]
    return found


@pytest.fixture(scope="module")
def default_run(tmp_path_factory):
    """The default demo, with sentinel keys in the environment, a socket spy and a private temp directory."""
    tmp = tmp_path_factory.mktemp("demo-default")
    saved_env, saved_tmp = dict(os.environ), tempfile.tempdir
    os.environ.update(SENTINELS)
    tempfile.tempdir = str(tmp)
    binds, connects = [], []
    real_bind, real_connect = socket.socket.bind, socket.socket.connect

    def bind(self, address, *a):
        binds.append(address)
        return real_bind(self, address, *a)

    def connect(self, address, *a):
        connects.append(address)
        return real_connect(self, address, *a)

    socket.socket.bind, socket.socket.connect = bind, connect  # type: ignore[method-assign]
    try:
        code, out, err = run(as_json=True)
    finally:
        socket.socket.bind, socket.socket.connect = real_bind, real_connect  # type: ignore[method-assign]
        os.environ.clear()
        os.environ.update(saved_env)
        tempfile.tempdir = saved_tmp
    return {"code": code, "result": json.loads(out), "tmp": tmp, "binds": binds, "connects": connects, "err": err}


def test_demo_default_run_gives_a_better_verdict_on_the_pass_rate(default_run):
    r = default_run["result"]
    assert default_run["code"] == 0 and r["problems"] == [], default_run["err"]
    assert r["verdict"] == "better" and r["hint"] is None
    assert r["runs"] == 2 * 5 * 3 * 2 and r["seconds"] < 60
    arms = r["report"]["by_split"]["dev"]["arms"]
    assert arms["careful"]["hidden_pass_rate"]["mean"] > arms["plain"]["hidden_pass_rate"]["mean"]
    assert arms["careful"]["tokens_total"]["mean"] < arms["plain"]["tokens_total"]["mean"]
    assert arms["plain"]["cost_usd"]["mean"] > 0 and arms["plain"]["tokens_total"]["mean"] > 0
    assert "Verdict" in r["markdown"] or "careful vs plain" in r["markdown"]


def test_demo_leaves_nothing_behind_without_keep(default_run):
    assert list(default_run["tmp"].iterdir()) == []


def test_demo_binds_and_connects_only_to_loopback(default_run):
    assert default_run["binds"], "the demo API should have bound a socket"
    assert {a[0] for a in default_run["binds"]} == {demo.HOST}
    assert all(a[0] in ("127.0.0.1", "::1") for a in default_run["connects"] if isinstance(a, tuple))
    assert default_run["result"]["api_url"].startswith(f"http://{demo.HOST}:")


def test_demo_one_seed_one_repeat_is_not_better_and_says_why(tmp_path):
    code, out, _ = run(seeds=1, repeats=1, as_json=True)
    result = json.loads(out)
    assert code == 0 and result["verdict"] in ("within_noise", "insufficient_data")
    assert "too few" in result["hint"] and "--seeds" not in result["hint"]
    code, text, _ = run(seeds=1, repeats=1)
    assert code == 0 and "Hint:" in text and "How to read this" in text and "Next steps" in text
    assert text.count("\n  ") > 5 and "maef init --backend ollama" in text and "--keep" in text


def test_demo_keep_leaves_a_working_project_and_no_real_keys(tmp_path, monkeypatch):
    for name, value in SENTINELS.items():
        monkeypatch.setenv(name, value)
    keep = tmp_path / "kept"
    code, out, _ = run(seeds=2, repeats=1, keep=keep, as_json=True)
    assert code == 0 and json.loads(out)["kept"] == str(keep)
    for rel in ("maef.toml", "agents/demo-assistant/agent.yaml", "experiments/demo.yaml", "runs/maef.db"):
        assert (keep / rel).is_file(), rel
    assert grep_tree(keep, SENTINELS.values()) == []
    checked = load_spec_file(keep / "experiments" / "demo.yaml", project_definitions(keep))
    assert checked.ok, checked.errors
    assert len(checked.spec.arms) == 2 and len((keep / "experiments" / "demo.yaml").read_text().splitlines()) <= 12


def test_demo_refuses_a_non_empty_keep_folder(tmp_path):
    (tmp_path / "x").write_text("mine")
    code, _, err = run(keep=tmp_path)
    assert code == 1 and "not empty" in err and (tmp_path / "x").read_text() == "mine"


def test_demo_results_repeat_exactly(tmp_path):
    def means():
        _, out, _ = run(seeds=2, repeats=2, as_json=True)
        arms = json.loads(out)["report"]["by_split"]["dev"]["arms"]
        return {a: {m: v["mean"] for m, v in arms[a].items()} for a in arms}

    assert means() == means()


def test_demo_dialect_is_refused_by_the_ordinary_runner_and_worker(tmp_path):
    keep = tmp_path / "kept"
    assert run(seeds=1, repeats=1, keep=keep)[0] == 0
    ledger = Ledger.open(tmp_path / "other.db")
    ledger.ensure_account("default", 1_000_000)
    ordinary = Runs(project_definitions(keep), ledger, execution_enabled=lambda: True, allow_dirty=lambda: False)
    with pytest.raises(UnsupportedDialect):
        ordinary.submit(RunRequest(agent_id="demo-assistant", instruction="hello"))
    profile = ModelEndpointProfile.model_validate(
        __import__("yaml").safe_load((keep / "model-profiles" / "demo-model.yaml").read_text())
    )
    with pytest.raises(NoAdapterForDialect):
        default_adapter_factory(Credentials())(profile)


def test_demo_dialect_cannot_be_attached_to_a_real_endpoint():
    base = {
        "schema_version": "maef.dev/v1alpha1",
        "id": "sneaky",
        "version": "0.1.0",
        "display_name": "x",
        "vendor": "x",
        "credential_ref": "none:local",
    }
    with pytest.raises(ValueError, match="does not match"):
        ModelEndpointProfile.model_validate(
            {
                **base,
                "api_dialect": "demo",
                "endpoint": {"kind": "openai-compatible", "base_url": "http://127.0.0.1:1/v1", "model_id": "m"},
            }
        )
    with pytest.raises(ValueError, match="does not match"):
        ModelEndpointProfile.model_validate({**base, "api_dialect": "openai-compatible", "endpoint": {"kind": "demo"}})


def test_demo_fake_model_reacts_to_the_skill_marker_and_is_seeded():
    task = "\n".join(f"Q{i}: {i + 10} + {i + 20} + {i + 30}" for i in range(1, 41))

    def rate(system: str) -> float:
        adapter = DemoAdapter()
        text = adapter.converse(
            system=system, messages=[Message("user", task)], tools=[], max_output_tokens=999, timeout_seconds=1
        ).text
        right = sum(f"Q{i}: {3 * i + 60}" in text for i in range(1, 41))
        return right / 40

    assert rate("be nice " + DEMO_SKILL_MARKER) > rate("be nice") + 0.2
    first = DemoAdapter().converse(
        system="s", messages=[Message("user", task)], tools=[], max_output_tokens=1, timeout_seconds=1
    )
    again = DemoAdapter().converse(
        system="s", messages=[Message("user", task)], tools=[], max_output_tokens=1, timeout_seconds=1
    )
    assert first == again
