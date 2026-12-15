"""`maef experiment new` (B.3, maef#528): an experiment from a question, by flags or by prompts. Offline."""

import shutil

import pytest
import yaml

from maef_api import cli, main
from maef_api import experiment_new as en
from maef_api.cli import main as cli_main
from maef_api.experiments import differing_factors, load_spec_file, plan_runs, project_definitions
from maef_api.runs import Runs
from test_api import PROFILE
from test_experiment_cli import Fake
from test_experiment_spec import make_project


@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = make_project(tmp_path)
    (root / "model-profiles" / "other-model.yaml").write_text(PROFILE.format(id="other-model", extra=""))
    agent = root / "agents" / "tdd-engineer"
    shutil.copy(agent / "SYSTEM.md", agent / "ALT.md")
    (agent / "ALT.md").write_text("Be brief.\n")
    monkeypatch.setenv("MAEF_HOME", str(root))
    monkeypatch.setattr(en, "_is_tty", lambda: False)
    return root


def new(capsys, *argv):
    code = cli_main(["experiment", "new", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


BASE = ("--agent", "tdd-engineer", "--task", "bowling", "--size", "smoke", "--no-run")
CASES = [
    ("prompt", ("--a", "SYSTEM.md", "--b", "ALT.md"), "instructions", 2),
    ("model", ("--a", "local-default", "--b", "other-model"), "model_profile", 2),
    ("skill", ("--skill", "python-sandbox"), "skills", 2),
    ("setting", ("--setting", "temperature", "--values", "0,0.7,1"), "runtime_settings", 3),
    ("harness", ("--a", "maef", "--b", "strands"), "harness", 2),
]


@pytest.mark.parametrize(("question", "flags", "factor", "arms"), CASES)
def test_every_question_writes_a_spec_that_loads_lints_and_plans(proj, capsys, question, flags, factor, arms):
    code, out, err = new(capsys, "t-" + question, "--question", question, *flags, *BASE)
    assert code == 0, err
    path = proj / "experiments" / f"t-{question}.yaml"
    text = path.read_text()
    assert text.count("#") > 8 and "split: dev" in text
    loaded = load_spec_file(path, project_definitions(proj))
    assert loaded.ok, loaded.errors
    assert differing_factors(loaded.arms) == [factor]
    assert factor not in yaml.safe_load(text)["fixed"]
    assert len(plan_runs(loaded.spec)) == arms * 5 * 1  # smoke: 5 seeds x 1 repeat
    assert {r.split for r in plan_runs(loaded.spec)} == {"dev"}
    assert f"runs: {arms * 5}" in out and "worst-case tokens:" in out and "estimated cost:" in out
    assert "lint: ok" in out
    assert "assumption" in out and "detects a difference" in out
    assert cli_main(["experiment", "plan", str(path)]) == 0


@pytest.mark.parametrize(("size", "seeds", "repeats"), [("smoke", 5, 1), ("standard", 20, 2), ("thorough", 40, 3)])
def test_size_sets_seeds_and_repeats(proj, capsys, size, seeds, repeats):
    argv = (
        "--agent",
        "tdd-engineer",
        "--task",
        "bowling",
        "--no-run",
        "--question",
        "skill",
        "--skill",
        "python-sandbox",
    )
    code, _out, err = new(capsys, "sized", "--size", size, *argv)
    assert code == 0, err
    loaded = load_spec_file(proj / "experiments" / "sized.yaml", project_definitions(proj))
    assert loaded.spec.repeats == repeats and len(plan_runs(loaded.spec)) == 2 * seeds * repeats


def test_non_tty_missing_flags_error_and_write_nothing(proj, capsys):
    code, _, err = new(capsys, "x1", "--agent", "tdd-engineer", "--question", "setting")
    assert code == 2
    for needle in ("--task", "--size", "--setting", "--values"):
        assert needle in err
    assert not (proj / "experiments" / "x1.yaml").exists()


def test_bad_names_and_unknown_things_are_refused(proj, capsys):
    argv = ("--question", "skill", "--skill", "python-sandbox", *BASE)
    assert new(capsys, "Bad_Name", *argv)[0] == 2
    assert "not a valid experiment name" in new(capsys, "X", *argv)[2]
    assert new(capsys, "ok-name", "--question", "skill", "--skill", "nope", *BASE)[0] == 2
    assert new(capsys, "ok-name", "--question", "model", "--a", "local-default", "--b", "ghost", *BASE)[0] == 2
    assert new(capsys, "ok-name", "--question", "setting", "--setting", "bogus", "--values", "1,2", *BASE)[0] == 2
    assert new(capsys, "ok-name", "--question", "harness", "--a", "maef", "--b", "maef", *BASE)[0] == 2
    assert not list((proj / "experiments").glob("ok-name*"))


def test_refuses_to_overwrite_without_force(proj, capsys):
    argv = ("--question", "skill", "--skill", "python-sandbox", *BASE)
    assert new(capsys, "dup", *argv)[0] == 0
    first = (proj / "experiments" / "dup.yaml").read_text()
    code, _, err = new(capsys, "dup", *argv, "--size", "standard")
    assert code == 2 and "--force" in err
    assert (proj / "experiments" / "dup.yaml").read_text() == first
    assert new(capsys, "dup", *argv, "--force")[0] == 0


def test_interactive_prompts_with_defaults_and_numbered_choices(proj, capsys, monkeypatch):
    monkeypatch.setattr(en, "_is_tty", lambda: True)
    prompts: list[str] = []
    # agent, question, skill (1 = first listed), task (default), size (1 = smoke), name (default), run it now?
    answers = iter(["tdd-engineer", "skill", "1", "", "1", "", "n"])

    def fake_input(prompt=""):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", fake_input)
    code, out, err = new(capsys)
    assert code == 0, err
    spec = yaml.safe_load((proj / "experiments" / "tdd-engineer-skill-test-driven-development.yaml").read_text())
    assert list(spec["arms"]) == ["with-skill", "without-skill"] and spec["repeats"] == 1
    assert any("Run it now? [y/N]" in p for p in prompts) and "not running" in out


def test_interactive_yes_runs_through_run_fn(proj, capsys, monkeypatch):
    monkeypatch.setattr(en, "_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    started = []
    from types import SimpleNamespace

    args = SimpleNamespace(
        name="go", agent="tdd-engineer", question="skill", task="bowling", size="smoke", a=None, b=None,
        skill="python-sandbox", setting=None, values=None, force=False, yes=False, no_run=False,
    )  # fmt: skip
    assert en.run(args, run_fn=lambda p: started.append(p) or 0) == 0
    assert started == [proj / "experiments" / "go.yaml"]


def test_non_tty_without_yes_does_not_run(proj, capsys):
    started = []
    from types import SimpleNamespace

    args = SimpleNamespace(
        name="nr", agent="tdd-engineer", question="skill", task="bowling", size="smoke", a=None, b=None,
        skill="python-sandbox", setting=None, values=None, force=False, yes=False, no_run=False,
    )  # fmt: skip
    assert en.run(args, run_fn=lambda p: started.append(p) or 0) == 0
    assert started == [] and "not running" in capsys.readouterr().out
    args.name, args.yes = "nr2", True
    assert en.run(args, run_fn=lambda p: started.append(p) or 0) == 0 and len(started) == 1


def test_smoke_experiment_runs_end_to_end_offline_with_yes(live_api, proj, monkeypatch, capsys):
    agent = proj / "agents" / "tdd-engineer" / "agent.yaml"
    data = yaml.safe_load(agent.read_text())
    data["tools"] = ["read_agent_file"]  # the fake model calls no tool, so no sandbox is needed
    agent.write_text(yaml.safe_dump(data, sort_keys=False))
    monkeypatch.setattr(
        main,
        "runs",
        Runs(
            project_definitions(proj),
            live_api.ledger,
            execution_enabled=main.execution_enabled,
            allow_dirty=main.allow_dirty,
        ),
    )
    fake = Fake(live_api, proj, proj / "experiments" / "e2e.yaml")
    started = []

    def start(path):
        code, _out, _err = fake.run(spec=path)
        started.append(code)
        return code

    args = cli._parser().parse_args(
        ["experiment", "new", "e2e", "--agent", "tdd-engineer", "--question", "model", "--a", "local-default",
         "--b", "other-model", "--task", "bowling", "--size", "smoke", "--yes"]
    )  # fmt: skip
    assert en.run(args, run_fn=start) == 0 and started == [0]
    detail = fake.client.experiment_get(fake.only_experiment())
    assert detail["status"] == "finished" and detail["progress"]["total"] == 2 * 5
