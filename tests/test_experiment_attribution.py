"""Attribution for factorial experiments: the model on synthetic data with known effects, and the CLI."""

import json

import numpy as np
import pytest
import yaml

from maef_api.cli import EXIT_FAILURE, EXIT_OK
from maef_api.cli import main as cli_main
from maef_api.experiments import attribution as at
from test_experiment_cli import fake  # noqa: F401  # the fixture
from test_experiment_spec import BASE

FACTORS = {"a": ["a0", "a1"], "b": ["b0", "b1"]}
CELLS = {f"a-{x}--b-{y}": {"a": x, "b": y} for x in FACTORS["a"] for y in FACTORS["b"]}


def table(rng, *, n_inst=24, repeats=1, binary=False, truth=(0.5, 0.0, 0.4), drop=(), sd_inst=1.0, noise=1.0):
    """A 2x2 table whose coefficients (effect coded, +1 for the second level) are `truth` = (a, b, a:b)."""
    shift = rng.normal(0, sd_inst, n_inst)
    rows, n = [], 0
    for i in range(n_inst):
        for arm, levels in CELLS.items():
            if arm in drop:
                continue
            ca, cb = (1 if levels["a"] == "a1" else -1), (1 if levels["b"] == "b1" else -1)
            eta = 0.3 + truth[0] * ca + truth[1] * cb + truth[2] * ca * cb + shift[i]
            for r in range(repeats):
                value = float(rng.random() < 1 / (1 + np.exp(-eta))) if binary else eta + rng.normal(0, noise)
                rows.append(
                    at.TableRow(
                        run_id=f"r{n}",
                        arm=arm,
                        seed=i,
                        noise=0,
                        repeat=r + 1,
                        instance=f"{i}:0",
                        levels=levels,
                        value=value,
                    )
                )
                n += 1
    return at.AttributionTable(
        experiment_id="exp",
        metric="m",
        binary=binary,
        status="finished",
        factors=FACTORS,
        cells=CELLS,
        fraction=None,
        rows=rows,
    )


def by_term(report):
    return {e.term: e for e in report.effects}


def test_attribution_recovers_a_main_effect_and_an_interaction_and_flags_the_null():
    report = at.fit(table(np.random.default_rng(3), n_inst=60, truth=(0.6, 0.0, 0.4), sd_inst=0.5, noise=0.5))
    terms = by_term(report)
    a, b, ab = terms["a[a1]"], terms["b[b1]"], terms["a[a1]:b[b1]"]
    assert a.estimate == pytest.approx(0.6, abs=0.15) and not a.within_noise
    assert ab.estimate == pytest.approx(0.4, abs=0.15) and not ab.within_noise
    assert b.within_noise is True and b.ci_low is not None and b.ci_high is not None and b.ci_low < 0 < b.ci_high
    assert a.effect_estimate == pytest.approx(2 * a.estimate)  # the full second-minus-first difference
    assert report.kind == "continuous" and report.balanced and report.missing_cells == []
    assert {c.n_runs for c in report.cells} == {60}


def test_attribution_variance_shares_add_up_and_find_the_instance_variance():
    report = at.fit(table(np.random.default_rng(4), n_inst=80, truth=(0.3, 0.0, 0.0), sd_inst=2.0, noise=0.5))
    v = report.variance
    assert v.fixed is not None and v.instance is not None and v.residual is not None
    assert v.fixed + v.instance + v.residual == pytest.approx(1.0)
    assert v.instance > 0.6 and v.instance > v.fixed  # the instance dominates
    assert v.variance_instance == pytest.approx(4.0, rel=0.4)


def test_attribution_runs_on_unbalanced_data_and_reports_the_missing_cell():
    report = at.fit(table(np.random.default_rng(5), drop=("a-a1--b-b1",)))
    assert report.missing_cells == ["a-a1--b-b1"] and not report.balanced
    cell = next(c for c in report.cells if c.arm == "a-a1--b-b1")
    assert cell.n_runs == 0 and cell.mean is None
    interaction = by_term(report)["a[a1]:b[b1]"]
    assert interaction.estimate is None and interaction.aliased_with  # nothing left to estimate it from
    assert any("no finished scored run" in w for w in report.warnings)
    assert by_term(report)["a[a1]"].estimate is not None


def test_attribution_runs_when_the_runs_per_cell_differ():
    rng = np.random.default_rng(6)
    t = table(rng, repeats=2)
    t.rows = [r for r in t.rows if not (r.arm == "a-a0--b-b0" and r.repeat == 2 and r.seed % 2)]
    report = at.fit(t)
    counts = {c.arm: c.n_runs for c in report.cells}
    assert counts["a-a0--b-b0"] < counts["a-a1--b-b1"] and not report.balanced
    assert report.missing_cells == []


def test_attribution_binary_metric_goes_through_the_logistic_path():
    report = at.fit(table(np.random.default_rng(7), n_inst=60, binary=True, truth=(0.8, 0.0, 0.0), repeats=2))
    assert report.kind == "binary" and "logistic" in report.model and "log-odds" in report.scale
    terms = by_term(report)
    assert terms["a[a1]"].estimate == pytest.approx(0.8, abs=0.35) and not terms["a[a1]"].within_noise
    assert terms["b[b1]"].within_noise is True
    assert report.variance.scale.startswith("0/1")


def test_attribution_refuses_data_it_cannot_fit():
    t = table(np.random.default_rng(8), n_inst=1)
    with pytest.raises(at.AttributionError, match="at least 2 instances"):
        at.fit(t)
    constant = table(np.random.default_rng(8))
    constant.rows = [r.model_copy(update={"value": 1.0}) for r in constant.rows]
    with pytest.raises(at.AttributionError, match="same value"):
        at.fit(constant)


def test_attribution_report_is_valid_json_and_renders_text():
    report = at.fit(table(np.random.default_rng(9), drop=("a-a1--b-b1",)))
    json.dumps(report.model_dump(mode="json"), allow_nan=False)
    text = at.render_text(report)
    assert "a[a1]" in text and "missing cells: a-a1--b-b1" in text and "variance shares" in text


# --- coverage (slow) ---


def _coverage(binary: bool, datasets: int, **kw) -> dict[str, float]:
    truth = {"a[a1]": 0.5, "b[b1]": 0.0, "a[a1]:b[b1]": 0.4}
    hits = dict.fromkeys(truth, 0)
    rng = np.random.default_rng(2026 + int(binary))
    for _ in range(datasets):
        terms = by_term(at.fit(table(rng, binary=binary, truth=(0.5, 0.0, 0.4), **kw)))
        for name, value in truth.items():
            e = terms[name]
            assert e.ci_low is not None and e.ci_high is not None
            hits[name] += e.ci_low <= value <= e.ci_high
    return {k: v / datasets for k, v in hits.items()}


@pytest.mark.slow
def test_attribution_coverage_linear_ci_covers_the_truth_in_at_least_90_percent():
    rates = _coverage(False, 200, n_inst=24, repeats=2, sd_inst=1.0, noise=1.0)
    assert min(rates.values()) >= 0.90, rates


@pytest.mark.slow
def test_attribution_coverage_binary_ci_covers_the_truth_in_at_least_90_percent():
    # the truth is the conditional (instance-level) log-odds; the GEE estimates the marginal one, a few percent
    # smaller at this instance variance, which is far inside the interval
    rates = _coverage(True, 200, n_inst=40, repeats=2, sd_inst=0.5)
    assert min(rates.values()) >= 0.90, rates


# --- the CLI end to end ---


def factorial_spec(**over):
    spec = {k: v for k, v in BASE.items() if k not in ("arms", "fixed")}
    return {
        **spec,
        "id": "cli-factorial",
        "design": "factorial",
        "base": "tdd-engineer",
        "factors": {
            "skills": {"full": {}, "ablated": {"skills": {"remove": ["skills/python-sandbox.md"]}}},
            "mode": {"on-demand": {}, "inline": {"runtime": {"skills_mode": "inline"}}},
        },
        "task": {"family": "bowling", "noise_levels": [0], "seeds": [1, 2, 3, 4, 5, 6]},
        "repeats": 1,
        "metrics": ["hidden_pass_rate", "success_rate"],
        **over,
    }


def varied_grader():
    counter = {"n": 0}

    def grade(source, cases, directory):
        counter["n"] += 1
        passed = (counter["n"] * 7) % 5
        return {"passed": passed, "failed": 4 - passed, "total": 4, "errors": []}

    return grade


def test_attribution_cli_prints_the_json_of_a_factorial_experiment(fake, capsys):  # noqa: F811
    path = fake.root / "experiments" / "factorial.yaml"
    path.write_text(yaml.safe_dump(factorial_spec(), sort_keys=False))
    code, _, err = fake.run(spec=path, grader=varied_grader())
    assert code == 0, err
    exp_id = fake.only_experiment()
    capsys.readouterr()
    assert (
        cli_main(
            ["experiment", "attribute", exp_id, "--metric", "hidden_pass_rate", "--format", "json"], client=fake.client
        )
        == EXIT_OK
    )
    value = json.loads(capsys.readouterr().out)
    assert set(value) == set(at.AttributionReport.model_fields)
    assert value["metric"] == "hidden_pass_rate" and value["kind"] == "continuous"
    assert value["n_obs"] == 24 and value["n_instances"] == 6 and value["balanced"] is True
    assert [e["term"] for e in value["effects"]] == ["skills[ablated]", "mode[inline]", "skills[ablated]:mode[inline]"]
    assert set(value["effects"][0]) == set(at.EffectOut.model_fields)
    assert {c["arm"] for c in value["cells"]} == set(CELL_ARMS)
    assert cli_main(["experiment", "attribute", exp_id, "--metric", "hidden_pass_rate"], client=fake.client) == EXIT_OK
    assert "variance shares" in capsys.readouterr().out
    # a metric the experiment does not have
    assert cli_main(["experiment", "attribute", exp_id, "--metric", "nope"], client=fake.client) == EXIT_FAILURE
    assert "not one of the experiment's metrics" in capsys.readouterr().err


CELL_ARMS = [
    "skills-full--mode-on-demand",
    "skills-full--mode-inline",
    "skills-ablated--mode-on-demand",
    "skills-ablated--mode-inline",
]


def test_attribution_cli_refuses_an_experiment_that_is_not_factorial(fake, capsys):  # noqa: F811
    code, _, err = fake.run()
    assert code == 0, err
    capsys.readouterr()
    exp_id = fake.only_experiment()
    assert (
        cli_main(["experiment", "attribute", exp_id, "--metric", "hidden_pass_rate"], client=fake.client)
        == EXIT_FAILURE
    )
    assert "attribution needs design: factorial" in capsys.readouterr().err


def test_attribution_cli_says_how_to_install_statsmodels_when_it_is_missing(fake, capsys, monkeypatch):  # noqa: F811
    def missing():
        raise at.StatsUnavailable

    monkeypatch.setattr(at, "require_statsmodels", missing)
    assert cli_main(["experiment", "attribute", "any", "--metric", "m"], client=fake.client) == EXIT_FAILURE
    assert "install with: uv pip install 'maef-control-plane[stats]'" in capsys.readouterr().err


def test_a_factorial_experiment_runs_each_cell_with_its_own_overlay(fake):  # noqa: F811
    from maef_api.experiments import project_definitions
    from maef_api.experiments.spec import ExperimentSpec
    from maef_api.render import render_agent

    path = fake.root / "experiments" / "factorial.yaml"
    path.write_text(yaml.safe_dump(factorial_spec(), sort_keys=False))
    code, _, err = fake.run(spec=path, grader=varied_grader())
    assert code == 0, err
    exp_id = fake.only_experiment()
    spec = ExperimentSpec.model_validate(yaml.safe_load(fake.client.experiment_spec(exp_id)))
    arms = fake.client.experiment_get(exp_id)["arms"]
    runs = fake.api.ledger.list()
    assert len(runs) == 24 and {r.status for r in runs} == {"succeeded"}
    # every run was pinned to exactly the digest its arm was planned with
    by_arm: dict[str, set[str]] = {}
    for r in runs:
        by_arm.setdefault(r.experiment.arm, set()).add(r.definition_digest)
    assert {a: {arms[a]["definition_digest"]} for a in arms} == by_arm
    assert len({arms[a]["definition_digest"] for a in arms}) == 4
    # the model saw, per cell, the request the spec's overlay renders; the cells differ only in their factor levels
    defs = project_definitions(fake.root)
    base = render_agent(defs, "tdd-engineer")
    rendered = {a: render_agent(defs, "tdd-engineer", overrides=spec.arms[a].overrides) for a in spec.arms}
    sent = {call["system"] for call in fake.api.adapter.calls}
    assert sent == {r.system for r in rendered.values()}
    for arm, r in rendered.items():
        levels = spec.factorial_cells()[arm]
        assert (r.request == base.request) == (levels["mode"] == "on-demand"), arm
        # on demand the skills are not in the request at all (the ablation shows in the pinned files, hence the digest)
        assert (r.system != base.system) == (levels["mode"] == "inline"), arm
        assert r.pinned.agent.skills == (
            base.pinned.agent.skills[:1] if levels["skills"] == "ablated" else base.pinned.agent.skills
        )
