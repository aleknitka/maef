"""The regression gate (6.3, maef#471): `maef agent gate` and the gate on `maef agent promote`. Offline.

The end-to-end tests run the real API in process (no socket) with a worker that answers with the demo's fake model
(`adapters/demo.py`): its answers get better or worse with the agent's skill, so a git revision of the demo agent
with the skill removed is a deliberate regression, and one with only a changed sentence is an equivalent candidate.
"""

import functools
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from maef_api import demo, gate, main
from maef_api import experiment_new as en
from maef_api.adapters.demo import DemoAdapter
from maef_api.artifacts import LocalArtifactStore
from maef_api.auth import issue_worker_credential
from maef_api.channel import LocalChannel
from maef_api.cli import main as cli_main
from maef_api.client import AsgiTransport, MaefClient
from maef_api.credentials import Credentials
from maef_api.experiments import drive, project_definitions
from maef_api.experiments import spec as spec_mod
from maef_api.experiments import stats as st
from maef_api.ledger import Ledger
from maef_api.models import SUPPORTED_DIALECTS
from maef_api.registry import ModelProfileRegistry
from maef_api.runs import Runs
from maef_api.worker import Worker

AGENT = demo.DEMO_AGENT


def git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def commit_agent(root: Path, message: str, *, skills: bool, extra_instructions: str = "") -> str:
    """Commit the demo agent with (or without) the double-check skill in its skills; returns the commit sha."""
    agent_yaml = root / "agents" / AGENT / "agent.yaml"
    text = demo.AGENT_YAML.replace("skills: []", "skills: [skills/double-check.md]" if skills else "skills: []")
    agent_yaml.write_text(text, encoding="utf-8")
    (root / "agents" / AGENT / "SYSTEM.md").write_text(demo.SYSTEM_MD + extra_instructions, encoding="utf-8")
    git(root, "add", "agents")
    git(root, "commit", "--quiet", "--allow-empty", "-m", message)
    return git(root, "rev-parse", "HEAD")


class Stack:
    """A demo project, the API over it, and a worker with the demo's fake model."""

    def __init__(self, root: Path, client: MaefClient, worker: Worker):
        self.root, self.client, self.worker = root, client, worker

    def drain(self, _seconds: float = 0) -> None:
        while self.worker.run_once():
            pass

    def gate(self, capsys, *argv: str) -> tuple[int, str, str]:
        code = cli_main(["agent", "gate", AGENT, "--task", "demo", *argv], client=self.client)
        out = capsys.readouterr()
        return code, out.out, out.err


def _running(root: Path, revisions: dict):
    """A Stack over the committed demo project at `root`: the API in process and an inline worker."""
    with demo.clean_environment(root):
        ledger = Ledger.open(root / "runs" / "maef.db")
        ledger.ensure_account("default", 5_000_000)
        blobs = LocalArtifactStore(root / "artifacts")
        runs = Runs(
            project_definitions(root),
            ledger,
            execution_enabled=lambda: True,
            allow_dirty=lambda: False,
            supported_dialects=(*SUPPORTED_DIALECTS, "demo"),
        )
        patched = {name: getattr(main, name) for name in ("ledger", "artifacts", "model_profiles", "runs", "PROJECT")}
        limit = main.token_limiter.limit
        main.ledger, main.artifacts, main.runs, main.PROJECT = ledger, blobs, runs, root
        main.model_profiles = ModelProfileRegistry(root / "model-profiles")
        main.token_limiter.limit = 1_000_000
        issue_worker_credential(ledger, "gate-worker")
        adapter = DemoAdapter()
        worker = Worker(
            LocalChannel(ledger, artifacts=blobs),
            lambda profile: adapter,
            worker_id="gate-worker",
            credentials=Credentials(),
            project_root=lambda: root,
        )
        s = Stack(root, MaefClient(AsgiTransport(main.app)), worker)
        s.revisions = revisions  # type: ignore[attr-defined]
        s.ledger, s.blobs = ledger, blobs  # type: ignore[attr-defined]
        original = drive.run_experiment
        # The gate drives `run_experiment` as `experiment run` does; here the worker runs inline and grading is the
        # demo's in-process grader (no container).
        drive.run_experiment = functools.partial(original, grader=demo.demo_grader, sleep=s.drain, poll_seconds=0)  # type: ignore[assignment]
        try:
            yield s
        finally:
            drive.run_experiment = original
            for name, value in patched.items():
                setattr(main, name, value)
            main.token_limiter.limit = limit


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    root = tmp_path_factory.mktemp("gate-project").resolve()
    demo.write_project(root, seeds=1, repeats=1)
    revisions = {
        "released": commit_agent(root, "released: careful", skills=True),
        "worse": None,
        "equivalent": None,
    }
    revisions["equivalent"] = commit_agent(
        root, "same skill, a longer system prompt", skills=True, extra_instructions="Be kind.\n"
    )
    revisions["worse"] = commit_agent(root, "drop the skill", skills=False)
    git(root, "tag", f"agent/{AGENT}/v1", revisions["released"])
    yield from _running(root, revisions)


def commit_component_agent(root: Path, message: str, *, component: bool, extra_instructions: str = "") -> str:
    """Like `commit_agent`, but the double-check skill is the component skill/double-check@1.0.0, locked in
    maef.lock (or no skill at all)."""
    from maef_api import lockfile

    folder = root / "skills" / "double-check"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "component.yaml").write_text(
        "kind: skill\nname: double-check\nversion: 1.0.0\ndescription: Double-check sums.\n", encoding="utf-8"
    )
    (folder / "SKILL.md").write_text(
        f"---\nname: double-check\ndescription: Double-check sums.\n---\n{demo.SKILL_MD}", encoding="utf-8"
    )
    (root / "agents" / AGENT / "SYSTEM.md").write_text(demo.SYSTEM_MD + extra_instructions, encoding="utf-8")
    text = demo.AGENT_YAML + ("components: [skill/double-check@1.0.0]\n" if component else "")
    (root / "agents" / AGENT / "agent.yaml").write_text(text, encoding="utf-8")
    if component:
        new, _changes, _warnings = lockfile.compute_lock(project_definitions(root), None)
        lockfile.write_lock(root, new)
    git(root, "add", "-A")
    git(root, "commit", "--quiet", "--allow-empty", "-m", message)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def component_stack(tmp_path_factory):
    root = tmp_path_factory.mktemp("gate-component-project").resolve()
    demo.write_project(root, seeds=1, repeats=1)
    revisions = {
        "released": commit_component_agent(root, "released: the skill is a component", component=True),
        "equivalent": None,
        "worse": None,
    }
    revisions["equivalent"] = commit_component_agent(
        root, "same component, a longer system prompt", component=True, extra_instructions="Be kind.\n"
    )
    revisions["worse"] = commit_component_agent(root, "drop the component", component=False)
    git(root, "tag", f"agent/{AGENT}/v1", revisions["released"])
    yield from _running(root, revisions)


def first_experiment_id(out: str) -> str:
    return next(line.split()[-1] for line in out.splitlines() if line.startswith("experiment:"))


# --- the rule, without running anything ---


def gate_spec(split="validation") -> spec_mod.ExperimentSpec:
    return spec_mod.ExperimentSpec.model_validate(
        {
            "schema_version": "maef.dev/v1alpha1",
            "id": "gate-unit",
            "question": "q",
            "arms": {
                "released": {"agent": AGENT, "revision": "a" * 40},
                "candidate": {"agent": AGENT, "revision": "b" * 40},
            },
            "fixed": [],
            "task": {"family": "demo", "noise_levels": [0], "seeds": {"start": 1, "count": 8}},
            "split": split,
            "repeats": 1,
            "metrics": ["hidden_pass_rate", "cost_usd", "tokens_total"],
        }
    )


def table(released: dict[str, list[float]], candidate: dict[str, list[float]]) -> dict:
    """A results table with one counted row per value: each list is one metric's values over seeds 1..n."""
    rows = []
    for arm, values in (("released", released), ("candidate", candidate)):
        n = max(len(v) for v in values.values())
        for i in range(n):
            row = {"arm": arm, "seed": i + 1, "noise": 0, "repeat": 1, "split": "validation", "counted": True}
            row.update({metric: v[i] for metric, v in values.items()})
            rows.append(row)
    return {"rows": rows}


GOOD = [0.8, 0.7, 0.9, 0.8, 0.75, 0.85, 0.8, 0.9]
COST = [1.0, 1.1, 0.9, 1.0, 1.05, 0.95, 1.0, 1.0]
TOKENS = [1000.0, 1100.0, 900.0, 1000.0, 1050.0, 950.0, 1000.0, 1000.0]


def evaluate(candidate: dict[str, list[float]], margins=None, **kw) -> gate.GateResult:
    released = {"hidden_pass_rate": GOOD, "cost_usd": COST, "tokens_total": TOKENS}
    return gate.evaluate(
        gate_spec(),
        table(released, candidate),
        margins or gate.build_margins(),
        experiment_id="e1",
        status="finished",
        **kw,
    )


def test_parse_margin_absolute_and_relative():
    assert gate.parse_margin("hidden_pass_rate=0.02") == ("hidden_pass_rate", gate.Margin(0.02, False))
    assert gate.parse_margin("cost_usd=15%") == ("cost_usd", gate.Margin(0.15, True))
    assert gate.parse_margin(" tokens_total = 0 ") == ("tokens_total", gate.Margin(0.0, False))
    for bad in ("hidden_pass_rate", "=0.1", "cost_usd=abc", "cost_usd=-5%", "cost_usd=%", "Cost=1"):
        with pytest.raises(gate.GateError, match="--margin"):
            gate.parse_margin(bad)


def test_default_margins_and_overrides_in_build_margins():
    margins = gate.build_margins()
    assert margins == {
        "hidden_pass_rate": gate.Margin(0.05),
        "cost_usd": gate.Margin(0.10, True),
        "tokens_total": gate.Margin(0.10, True),
    }
    custom = gate.build_margins(["hidden_pass_rate=0.2", "cost_usd=25%"], ["turns"])
    assert custom["hidden_pass_rate"] == gate.Margin(0.2) and custom["cost_usd"] == gate.Margin(0.25, True)
    assert "turns" in custom and custom["tokens_total"] == gate.Margin(0.10, True)
    with pytest.raises(gate.GateError, match="not in the metric registry"):
        gate.build_margins(extra_metrics=["no_such_metric"])
    with pytest.raises(gate.GateError, match="no better direction"):
        gate.build_margins(extra_metrics=["test_runs"])


def test_interval_level_is_95_for_every_metric_without_correction():
    assert gate.ci_level(1) == pytest.approx(0.95) and gate.ci_level(3) == pytest.approx(0.95)
    result = evaluate({"hidden_pass_rate": GOOD, "cost_usd": COST, "tokens_total": TOKENS})
    assert result.ci == pytest.approx(0.95)
    # The interval is the existing paired bootstrap at that level: same numbers as stats.compare.
    obs = [st.Observation("released", i + 1, 0, 1, v) for i, v in enumerate(GOOD)]
    obs += [st.Observation("candidate", i + 1, 0, 1, v) for i, v in enumerate(GOOD)]
    c = st.compare(obs, "released", "candidate", metric="hidden_pass_rate", higher_is_better=True,
                   seed=st.derive_seed(0, "hidden_pass_rate", "candidate"), ci=result.ci)  # fmt: skip
    m = next(m for m in result.metrics if m.metric == "hidden_pass_rate")
    assert (m.ci_low, m.ci_high) == (c.diff.ci_low, c.diff.ci_high) and m.diff == c.diff.mean == 0


def test_an_equal_candidate_passes_and_says_within_the_margin():
    result = evaluate({"hidden_pass_rate": GOOD, "cost_usd": COST, "tokens_total": TOKENS})
    assert result.passed and result.exit_code == 0 and {m.status for m in result.metrics} == {"pass"}
    assert "within the margin" in "\n".join(result.lines()) and "PASS" in "\n".join(result.lines())


def test_a_worse_pass_rate_fails_and_the_report_says_by_how_much():
    worse = [v - 0.3 for v in GOOD]
    result = evaluate({"hidden_pass_rate": worse, "cost_usd": COST, "tokens_total": TOKENS})
    assert result.exit_code == 1 and result.to_dict()["failing"] == ["hidden_pass_rate"]
    m = result.metrics[0]
    assert m.diff == pytest.approx(-0.3) and m.ci_low == pytest.approx(-0.3) and m.shortfall == pytest.approx(0.25)
    text = "\n".join(result.lines())
    assert "FAIL hidden_pass_rate" in text and "0.25 below the allowed -0.05" in text


def test_pass_rate_uses_an_absolute_margin_and_cost_and_tokens_a_relative_one():
    # 0.04 worse on the pass rate is inside 0.05 absolute; 0.04 would be far outside a 5% relative margin.
    near = [v - 0.04 for v in GOOD]
    ok = evaluate({"hidden_pass_rate": near, "cost_usd": COST, "tokens_total": TOKENS})
    assert ok.metrics[0].status == "pass" and ok.metrics[0].allowed == pytest.approx(0.05)
    # cost +8% of the released mean (1.0): inside the relative 10%; +12% is outside.
    mean = sum(COST) / len(COST)
    for rise, want in ((0.08, "pass"), (0.12, "fail")):
        r = evaluate({"hidden_pass_rate": GOOD, "cost_usd": [c + rise * mean for c in COST], "tokens_total": TOKENS})
        cost = next(m for m in r.metrics if m.metric == "cost_usd")
        assert cost.allowed == pytest.approx(0.10 * mean) and cost.status == want
        assert cost.diff == pytest.approx(-rise * mean)  # lower is better: a rise is a negative oriented diff
    mean_tokens = sum(TOKENS) / len(TOKENS)
    r = evaluate({"hidden_pass_rate": GOOD, "cost_usd": COST, "tokens_total": [t * 1.2 for t in TOKENS]})
    tokens = next(m for m in r.metrics if m.metric == "tokens_total")
    assert tokens.status == "fail" and tokens.allowed == pytest.approx(0.10 * mean_tokens)
    assert r.to_dict()["failing"] == ["tokens_total"]
    # A cheaper candidate is better, never a failure.
    cheaper = evaluate({"hidden_pass_rate": GOOD, "cost_usd": [c * 0.5 for c in COST], "tokens_total": TOKENS})
    assert cheaper.passed and next(m for m in cheaper.metrics if m.metric == "cost_usd").diff > 0


def test_margin_override_changes_the_verdict():
    near = [v - 0.2 for v in GOOD]
    cand = {"hidden_pass_rate": near, "cost_usd": COST, "tokens_total": TOKENS}
    assert evaluate(cand).exit_code == 1
    assert evaluate(cand, gate.build_margins(["hidden_pass_rate=0.3"])).exit_code == 0
    assert evaluate(cand, gate.build_margins(["hidden_pass_rate=30%"])).exit_code == 0  # relative: 30% of ~0.81


def test_too_little_data_is_no_verdict_never_a_pass():
    cand = {"hidden_pass_rate": GOOD[:1], "cost_usd": COST[:1], "tokens_total": TOKENS[:1]}
    released = {"hidden_pass_rate": GOOD[:1], "cost_usd": COST[:1], "tokens_total": TOKENS[:1]}
    result = gate.evaluate(
        gate_spec(), table(released, cand), gate.build_margins(), experiment_id="e1", status="finished"
    )
    assert result.verdict == "insufficient_data" and result.exit_code == 2 and not result.passed
    assert {m.status for m in result.metrics} == {"insufficient"}
    assert "raise the seeds or repeats" in "\n".join(result.lines())
    # A metric with no values at all is insufficient too, and a real failure still wins the exit code.
    mixed = evaluate({"hidden_pass_rate": [v - 0.5 for v in GOOD], "cost_usd": [None] * 8, "tokens_total": TOKENS})
    assert [m.status for m in mixed.metrics] == ["fail", "insufficient", "pass"] and mixed.exit_code == 1


def test_a_gate_experiment_must_be_finished_and_use_only_the_validation_split():
    released = {"hidden_pass_rate": GOOD}
    cand = {"hidden_pass_rate": GOOD}
    margins = gate.build_margins(["hidden_pass_rate=0.05"])
    with pytest.raises(gate.GateError, match="not finished"):
        gate.evaluate(gate_spec(), table(released, cand), margins, experiment_id="e1", status="running")
    for split in ("dev", "test"):
        with pytest.raises(gate.GateError, match="validation split"):
            gate.evaluate(gate_spec(split), table(released, cand), margins, experiment_id="e1", status="finished")
    bad = table(released, cand)
    bad["rows"][0]["split"] = "test"
    with pytest.raises(gate.GateError, match="outside the validation split"):
        gate.evaluate(gate_spec(), bad, margins, experiment_id="e1", status="finished")


# --- the command, end to end on the fake model ---


def test_worse_candidate_is_refused_with_exit_1_and_the_metric_named(stack, capsys):
    code, out, err = stack.gate(capsys, "--candidate", stack.revisions["worse"], "--size", "smoke", "--yes")
    assert code == 1, out + err
    assert "FAIL hidden_pass_rate" in out and "below the allowed -0.05" in out and "FAIL:" in out
    assert "released:" in out and f"{AGENT} v1" in out  # the release was found from its tag
    assert "split validation" in out and "for each of 3 metrics (all must pass)" in out


def test_the_gate_experiment_is_a_two_arm_validation_split_spec(stack, capsys):
    ids = {e["id"] for e in stack.client.experiment_list()}
    assert ids, "the previous test ran a gate experiment"
    (path,) = [p for p in (stack.root / "experiments").glob("gate-*.yaml") if stack.revisions["worse"][:7] in p.name]
    loaded = spec_mod.load_spec_file(path, project_definitions(stack.root))
    assert loaded.ok, loaded.errors
    spec = loaded.spec
    assert list(spec.arms) == ["released", "candidate"] and spec.split == "validation" and spec.fixed == []
    assert spec.arms["released"].revision == stack.revisions["released"]
    assert spec.arms["candidate"].revision == stack.revisions["worse"]
    assert spec.arms["released"].agent == spec.arms["candidate"].agent == AGENT
    # The seeds come from the validation split: the plan holds no dev or test seed.
    planned = spec_mod.plan_runs(spec)
    assert {p.split for p in planned} == {"validation"} and len({p.seed for p in planned}) == 5
    assert all(spec.split_of(p.seed) == "validation" for p in planned)
    assert all(
        ledger_slot.split == "validation"
        for e in stack.client.experiment_list()
        for ledger_slot in stack.ledger.experiment_slots(e["id"])
    )


def test_an_equivalent_candidate_passes_and_says_within_the_margin(stack, capsys):
    # Thirty seeds keep the interval narrow; a modest absolute margin makes the check about equivalence, not luck.
    code, out, err = stack.gate(
        capsys, "--candidate", stack.revisions["equivalent"], "--size", "standard", "--yes",
        "--margin", "hidden_pass_rate=0.15", "--margin", "cost_usd=40%", "--margin", "tokens_total=40%",
    )  # fmt: skip
    assert code == 0, out + err
    assert "PASS: the candidate is within the margin of the release on every gated metric" in out
    assert out.count("PASS") >= 4  # three metric rows and the verdict line


def test_experiment_flag_reevaluates_a_finished_gate_without_running_anything(stack, capsys, monkeypatch):
    before = {e["id"] for e in stack.client.experiment_list()}
    exp = sorted(before)[0]  # the worse-candidate gate, the first one run

    def boom(*a, **k):
        raise AssertionError("nothing may run")

    monkeypatch.setattr(drive, "run_experiment", boom)
    code, out, err = stack.gate(capsys, "--experiment", exp)
    assert code == 1 and "FAIL hidden_pass_rate" in out and exp in out, out + err
    # The same experiment with a margin that lets it through, and a bad experiment id.
    code, out, _ = stack.gate(capsys, "--experiment", exp, "--margin", "hidden_pass_rate=0.9",
                              "--margin", "cost_usd=900%", "--margin", "tokens_total=900%")  # fmt: skip
    assert code == 0 and "PASS:" in out
    code, _, err = stack.gate(capsys, "--experiment", "no-such-experiment")
    assert code == 2 and "cannot read experiment" in err
    assert {e["id"] for e in stack.client.experiment_list()} == before


def test_json_output_for_ci(stack, capsys):
    exp = sorted(e["id"] for e in stack.client.experiment_list())[0]
    code, out, _ = stack.gate(capsys, "--experiment", exp, "--json")
    assert code == 1
    data = json.loads(out)  # stdout is the JSON and nothing else
    assert data["verdict"] == "fail" and data["passed"] is False and data["exit_code"] == 1
    # The skill-less revision is less accurate and wordier: the pass rate and the tokens both regress.
    assert "hidden_pass_rate" in data["failing"] and data["experiment_id"] == exp
    by = {m["metric"]: m for m in data["metrics"]}
    assert set(by) == {"hidden_pass_rate", "cost_usd", "tokens_total"}
    assert by["hidden_pass_rate"]["status"] == "fail" and by["hidden_pass_rate"]["margin"]["relative"] is False
    assert by["cost_usd"]["margin"] == {"value": 0.1, "relative": True, "text": "10% of the released mean"}
    assert data["released_revision"] == stack.revisions["released"] and data["ci"] == pytest.approx(0.95)


def test_json_run_keeps_stdout_clean_and_no_run_runs_nothing(stack, capsys):
    before = len(stack.client.experiment_list())
    code, out, err = stack.gate(
        capsys, "--candidate", stack.revisions["worse"], "--size", "smoke", "--no-run", "--json"
    )
    assert code == 2 and out == "" and "not run" in err and "wrote experiments/gate-" in err
    assert len(stack.client.experiment_list()) == before


def test_not_a_terminal_and_no_yes_asks_nothing_and_gives_no_verdict(stack, capsys, monkeypatch):
    monkeypatch.setattr(en, "_is_tty", lambda: False)
    code, out, err = stack.gate(capsys, "--candidate", stack.revisions["worse"], "--size", "smoke")
    assert code == 2 and "not running (no terminal)" in out and "no verdict" in err


def test_one_seed_is_insufficient_data_with_exit_2(stack, capsys, monkeypatch):
    monkeypatch.setitem(en.SIZES, "smoke", (1, 1))
    code, out, err = stack.gate(capsys, "--candidate", stack.revisions["equivalent"], "--size", "smoke", "--yes")
    assert code == 2, out + err
    assert "NO DATA" in out and "raise the seeds or repeats" in out and "NO VERDICT" in out
    assert "PASS" not in out.replace("NO VERDICT", "")


def test_usage_errors_exit_2(stack, capsys):
    assert stack.gate(capsys)[0] == 2  # no --candidate and no --experiment
    code, _, err = stack.gate(capsys, "--candidate", "no-such-branch", "--yes")
    assert code == 2 and "cannot resolve --candidate" in err
    code, _, err = stack.gate(capsys, "--candidate", stack.revisions["worse"], "--margin", "oops")
    assert code == 2 and "--margin" in err
    code, _, err = stack.gate(capsys, "--candidate", stack.revisions["worse"], "--released", "v9")
    assert code == 2 and "cannot resolve the released revision" in err
    code, _, err = stack.gate(capsys, "--candidate", stack.revisions["released"], "--yes", "--size", "smoke")
    assert code == 2 and "identical" in err  # the candidate is the release: arms must differ


def test_with_no_release_there_is_nothing_to_compare(stack, capsys, tmp_path):
    with pytest.raises(gate.GateError, match="no release yet"):
        gate.released_revision(tmp_path, "nobody")


# --- promote needs a passing gate over an existing release ---

from maef_api.release import ReleaseError, next_version, promote, tag_release
from test_release import experiment_with
from test_release import project as release_project  # noqa: F401  (the fixture, registered under this name)

RA = "research-analyst"


@pytest.fixture
def project(release_project):  # noqa: F811
    return release_project


def release_once(project, tmp_path, **kw):
    """Promote arm b, merge the draft and tag it: the agent now has a release. -> (ledger, artifacts, experiment)."""
    ledger, artifacts, experiment = experiment_with(project, tmp_path)
    promotion = promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, **kw)
    git(project, "merge", "--no-edit", promotion.branch)
    tag_release(project, RA)
    # The release baked the `tight` variant in and dropped it; put it back so the next promotion can name it.
    path = project / "agents" / RA / "agent.yaml"
    data = yaml.safe_load(path.read_text())
    data["variants"] = {"tight": {"description": "A tighter budget.", "budget": {"max_turns": 4}}}
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    git(project, "commit", "-qam", "tight variant is back")
    return ledger, artifacts, experiment, promotion


def canned_gate(project, *, passes=True, same_definition=True) -> gate.GateResult:
    """A gate result for arm b (research-analyst@tight at HEAD), as `evaluate` makes it."""
    head = git(project, "rev-parse", "HEAD")
    arm = "research-analyst@tight" if same_definition else RA
    spec = spec_mod.ExperimentSpec.model_validate(
        {
            "schema_version": "maef.dev/v1alpha1",
            "id": "gate-canned",
            "question": "q",
            "arms": {"released": {"agent": RA, "revision": head}, "candidate": {"agent": arm, "revision": head}},
            "fixed": [],
            "task": {"family": "demo", "noise_levels": [0], "seeds": {"start": 1, "count": 8}},
            "split": "validation",
            "repeats": 1,
            "metrics": ["hidden_pass_rate"],
        }
    )
    delta = 0.0 if passes else -0.4
    rows = table({"hidden_pass_rate": GOOD}, {"hidden_pass_rate": [v + delta for v in GOOD]})
    return gate.evaluate(
        spec, rows, {"hidden_pass_rate": gate.Margin(0.05)}, experiment_id="gate-canned-1", status="finished"
    )


def test_a_first_release_is_not_gated(project, tmp_path):
    ledger, artifacts, experiment = experiment_with(project, tmp_path)

    def never(agent_ref, arm):
        raise AssertionError("a first release needs no gate")

    promotion = promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, gate=never)
    assert promotion.gate == "none (first release)"
    notes = (project / "runs" / "drafts" / promotion.draft_id / "agents" / RA / "RELEASES" / "v1.md").read_text()
    assert "- gate: none (first release)" in notes and "warning" not in "\n".join(promotion.lines())


def test_promoting_over_a_release_is_blocked_without_a_passing_gate(project, tmp_path):
    ledger, artifacts, experiment, _ = release_once(project, tmp_path)
    assert next_version(project, RA) == 2
    with pytest.raises(ReleaseError, match=r"needs a passing regression gate"):
        promote(project, experiment, "b", ledger=ledger, artifacts=artifacts)
    bad = canned_gate(project, passes=False)
    with pytest.raises(ReleaseError, match=r"(?s)did not pass.*FAIL hidden_pass_rate"):
        promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, gate=lambda ref, arm: bad)
    other = canned_gate(project, same_definition=False)
    with pytest.raises(ReleaseError, match="different definition"):
        promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, gate=lambda ref, arm: other)
    assert not list((project / "runs" / "drafts").glob("*/agents/*/RELEASES/v2.md")), "nothing was drafted"
    good = canned_gate(project)
    promotion = promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, gate=lambda ref, arm: good)
    assert promotion.version == 2 and promotion.gate.startswith("passed (pass (hidden_pass_rate) in gate-canned-1)")
    notes = (project / "runs" / "drafts" / promotion.draft_id / "agents" / RA / "RELEASES" / "v2.md").read_text()
    assert "- gate: passed" in notes and "gate-canned-1" in notes


def test_skip_gate_is_allowed_recorded_and_warned_about(project, tmp_path):
    ledger, artifacts, experiment, _ = release_once(project, tmp_path)
    promotion = promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, skip_gate=True, actor="tester")
    assert promotion.gate == "skipped (--skip-gate)"
    assert promotion.lines()[0].startswith("warning: the regression gate was skipped")
    notes = (project / "runs" / "drafts" / promotion.draft_id / "agents" / RA / "RELEASES" / "v2.md").read_text()
    assert "- gate: skipped (--skip-gate)" in notes
    audited = [r for r in ledger.audit_after() if r["action"] == "agent.promote" and f"{RA}/v2" in r["target"]]
    assert len(audited) == 1 and "gate=skipped" in audited[0]["outcome"]


def test_promote_cli_gate_flags(project, tmp_path, monkeypatch, capsys):
    _ledger, _artifacts, experiment, _ = release_once(project, tmp_path)
    monkeypatch.setenv("MAEF_HOME", str(project))
    monkeypatch.setenv("MAEF_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("MAEF_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(en, "_is_tty", lambda: False)
    asked = {}

    def evaluated(ledger_, artifacts_, experiment_id, margins):
        asked["id"], asked["margins"] = experiment_id, margins
        return canned_gate(project, passes=asked.get("passes", True))

    monkeypatch.setattr(gate, "evaluate_ledger", evaluated)
    # No gate flag: the gate would have to run now, which needs a terminal or --yes; it is refused, nothing drafted.
    code = cli_main(["agent", "promote", experiment, "b", "--task", "demo"])
    err = capsys.readouterr()
    assert code == 1 and "not running (no terminal)" in err.out and "the gate was not run" in err.err, err
    code = cli_main(["agent", "promote", experiment, "b", "--gate-experiment", "gate-canned-1"])
    out = capsys.readouterr()
    assert code == 0 and asked["id"] == "gate-canned-1" and "gate     passed" in out.out, out.err
    assert asked["margins"] == gate.build_margins()
    asked["passes"] = False
    code = cli_main(["agent", "promote", experiment, "b", "--gate-experiment", "gate-canned-1"])
    assert code == 1 and "did not pass" in capsys.readouterr().err
    code = cli_main(["agent", "promote", experiment, "b", "--skip-gate"])
    out = capsys.readouterr()
    assert code == 0 and "warning: the regression gate was skipped" in out.out and "gate     skipped" in out.out


def test_the_gate_works_for_an_agent_with_components(component_stack, capsys):
    """The released arm pins the component by its locked digest at the release revision; dropping the component is a
    regression, and the gate says so."""
    stack = component_stack
    code, out, err = stack.gate(capsys, "--candidate", stack.revisions["worse"], "--size", "smoke", "--yes")
    assert code == 1, out + err
    assert "FAIL hidden_pass_rate" in out and f"{AGENT} v1" in out
    code, out, err = stack.gate(
        capsys, "--candidate", stack.revisions["equivalent"], "--size", "standard", "--yes",
        "--margin", "hidden_pass_rate=0.15", "--margin", "cost_usd=40%", "--margin", "tokens_total=40%",
    )  # fmt: skip
    assert code == 0, out + err
