"""Plan, apply and state, locally (A.3, maef#478): the diff actions, the exit codes, the saved plan, and the
state record. The registry round trip is in test_oci_registry.py.
"""

import pytest

from maef_api.cli import main
from maef_api.experiments import project_definitions
from maef_api.ledger import Ledger
from maef_api.plan import (
    PlanError,
    apply_plan,
    build_plan,
    load_plan,
    save_plan,
    show_state,
)
from test_api import PROFILE
from test_components import skill, write


def project(root):
    write(root / "maef.toml", "")
    write(root / "model-profiles" / "local-default.yaml", PROFILE.format(id="local-default", extra=""))
    skill(root)
    write(
        root / "agents" / "demo" / "agent.yaml",
        "schema_version: maef.dev/v1alpha1\n"
        "id: demo\nversion: 0.1.0\ndisplay_name: Demo\ndescription: Plan probe.\n"
        "components: [skill/tdd@1.0.0]\n",
    )
    return root


def actions(plan):
    return {item.address: item.action for item in plan.items}


def test_plan_creates_then_is_unchanged_after_apply(tmp_path):
    root = project(tmp_path / "p")
    ledger = Ledger(tmp_path / "l.db")
    definitions = project_definitions(root)
    first = build_plan(definitions, ledger)
    assert actions(first) == {"component/skill/tdd": "create", "agent/demo": "create"}
    agent = next(item for item in first.items if item.address == "agent/demo")
    assert agent.caused_by == ("component/skill/tdd",)  # the dependency graph
    saved = tmp_path / "p.plan"
    save_plan(first, saved)
    loaded = load_plan(saved)
    assert loaded.document() == first.document()
    for line in apply_plan(loaded, definitions, ledger):
        assert "applied" in line or "lock" in line or "warning" in line
    assert {row["address"] for row in ledger.artifact_state()} == {"component/skill/tdd", "agent/demo"}
    second = build_plan(definitions, ledger)
    assert second.changes == []  # idempotence: apply, then plan, then no changes
    assert "No changes" in second.render()[-1]


def test_a_changed_component_updates_it_and_affects_the_agent(tmp_path):
    root = project(tmp_path / "p")
    ledger = Ledger(tmp_path / "l.db")
    definitions = project_definitions(root)
    apply_plan(build_plan(definitions, ledger), definitions, ledger)
    write(root / "skills" / "tdd" / "SKILL.md", "---\nname: tdd\ndescription: Test first.\n---\nChanged body.\n")
    plan = build_plan(project_definitions(root), ledger)
    assert actions(plan) == {"component/skill/tdd": "update", "agent/demo": "update"}
    agent = next(item for item in plan.items if item.address == "agent/demo")
    assert agent.caused_by == ("component/skill/tdd",)


def test_a_dropped_component_is_removed_from_the_state(tmp_path):
    root = project(tmp_path / "p")
    ledger = Ledger(tmp_path / "l.db")
    definitions = project_definitions(root)
    apply_plan(build_plan(definitions, ledger), definitions, ledger)
    write(
        root / "agents" / "demo" / "agent.yaml",
        "schema_version: maef.dev/v1alpha1\nid: demo\nversion: 0.2.0\ndisplay_name: Demo\ndescription: Plan probe.\n",
    )
    plan = build_plan(project_definitions(root), ledger)
    assert actions(plan)["component/skill/tdd"] == "remove"
    apply_plan(plan, project_definitions(root), ledger)
    # an agent that declares no components is not planned at all, so its record goes too
    assert ledger.artifact_state() == []


def test_cli_detailed_exitcode_and_state(tmp_path, monkeypatch, capsys):
    root = project(tmp_path / "p")
    (root / "runs").mkdir()
    Ledger.open(root / "runs" / "maef.db")
    monkeypatch.setenv("MAEF_HOME", str(root))
    assert main(["plan", "--detailed-exitcode"]) == 2
    plan = tmp_path / "p.plan"
    assert main(["plan", "-out", str(plan), "--detailed-exitcode"]) == 2
    assert main(["apply", str(plan)]) == 0
    assert main(["plan", "--detailed-exitcode"]) == 0
    capsys.readouterr()
    assert main(["state", "list"]) == 0
    listed = capsys.readouterr().out
    assert "component/skill/tdd" in listed and "agent/demo" in listed
    assert main(["state", "show", "agent/demo"]) == 0
    shown = capsys.readouterr().out
    assert "digest" in shown and "reference" in shown and "aliases" in shown


def test_state_show_knows_aliases_experiments_and_runs(tmp_path):
    root = project(tmp_path / "p")
    ledger = Ledger(tmp_path / "l.db")
    definitions = project_definitions(root)
    apply_plan(build_plan(definitions, ledger), definitions, ledger)
    agent = ledger.artifact_state("agent/demo")[0]
    ledger.record_alias_move(
        agent="demo",
        alias="champion",
        repository="127.0.0.1:5000/agents",
        from_digest="",
        to_digest=agent["digest"],
        experiment_id="exp-1",
        report_digest="sha256:" + "a" * 64,
        verdict="better",
        forced=False,
        reason="",
        actor="me",
    )
    shown = "\n".join(show_state("agent/demo", ledger))
    assert "@champion" in shown and "experiments -" in shown and "runs        -" in shown
    with pytest.raises(PlanError, match="not in the state"):
        show_state("agent/nope", ledger)
