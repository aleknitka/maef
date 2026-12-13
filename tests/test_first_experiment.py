"""The committed first experiment (`experiments/examples/reasoning-effort.yaml`) on the fake model.

The paid run uses two OpenRouter profiles; here the same profile ids point at the fake adapter, so the
committed spec runs unchanged apart from a smaller seed count and one repeat."""

import shutil

import pytest
import yaml

from maef_api import main
from maef_api.experiments import load_spec_file, plan_runs, project_definitions
from maef_api.runs import Runs
from test_api import PROFILE
from test_experiment_cli import Fake
from test_experiment_spec import REPO

SPEC_PATH = REPO / "experiments" / "examples" / "reasoning-effort.yaml"
FREE = "pricing: {input_usd_per_mtok: 0, output_usd_per_mtok: 0, source: test, as_of: 2026-12-13}\n"
PROFILE_IDS = ("openrouter-effort-low", "openrouter-effort-medium")


@pytest.fixture
def first(live_api, tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    for name in ("agents", "sandbox-profiles", "experiments"):
        shutil.copytree(REPO / name, root / name)
    (root / "model-profiles").mkdir()
    for pid in PROFILE_IDS:
        (root / "model-profiles" / f"{pid}.yaml").write_text(PROFILE.format(id=pid, extra=FREE))
    monkeypatch.setenv("MAEF_HOME", str(root))
    agent = root / "agents" / "tdd-engineer" / "agent.yaml"
    data = yaml.safe_load(agent.read_text())
    data["tools"] = ["read_agent_file"]  # the fake model calls no tool, so no sandbox is needed
    agent.write_text(yaml.safe_dump(data, sort_keys=False))
    monkeypatch.setattr(
        main,
        "runs",
        Runs(
            project_definitions(root),
            live_api.ledger,
            execution_enabled=main.execution_enabled,
            allow_dirty=main.allow_dirty,
        ),
    )
    spec = yaml.safe_load((root / "experiments" / "examples" / "reasoning-effort.yaml").read_text())
    spec["task"]["seeds"]["count"] = 2
    spec["repeats"] = 1
    small = root / "experiments" / "small.yaml"
    small.write_text(yaml.safe_dump(spec, sort_keys=False))
    return Fake(live_api, root, small)


def test_first_experiment_committed_spec_plans_ninety_runs_over_fifteen_instances(first):
    result = load_spec_file(
        first.root / "experiments" / "examples" / "reasoning-effort.yaml", project_definitions(first.root)
    )
    assert result.ok, result.errors
    spec = result.spec
    assert list(spec.arms) == ["low", "medium"] and spec.ceiling_usd == 0.50
    runs = plan_runs(spec)
    assert len(runs) == 2 * 5 * 3 * 3 == 90
    assert len({(r.seed, r.noise) for r in runs}) == 15
    from maef_api.experiments import differing_factors

    assert differing_factors(result.arms) == ["model_profile"]


def test_first_experiment_runs_end_to_end_on_the_fake_model(first):
    code, _out, err = first.run()
    assert code == 0, err
    exp_id = first.only_experiment()
    detail = first.client.experiment_get(exp_id)
    assert detail["status"] == "finished" and detail["progress"]["total"] == 2 * 2 * 3 == 12
    report = first.client.experiment_report(exp_id)
    assert set(report["arms"]) == {"low", "medium"} and report["baseline_arm"] == "low"
    spec = yaml.safe_load(first.spec_path.read_text())
    assert {c["metric"] for c in report["comparisons"]} == set(spec["metrics"])
    assert "by_arm" in report["losses"] and "cost" in report
    from maef_api.cli import main as cli_main

    assert cli_main(["experiment", "report", exp_id], client=first.client) == 0


def test_first_experiment_pilot_spec_plans_six_runs_over_three_instances(first):
    result = load_spec_file(
        first.root / "experiments" / "examples" / "reasoning-effort-pilot.yaml", project_definitions(first.root)
    )
    assert result.ok, result.errors
    runs = plan_runs(result.spec)
    assert len(runs) == 2 * 1 * 3 * 1 == 6
    assert len({(r.seed, r.noise) for r in runs}) == 3 and result.spec.ceiling_usd == 0.05
