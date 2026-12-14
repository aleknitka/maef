"""`design: factorial`: arms generated from factors, fractions with their aliases, and the refusals."""

import copy
import json

import pytest
import yaml

from maef_api.cli import EXIT_OK, EXIT_USAGE
from maef_api.cli import main as cli_main
from maef_api.experiments import ExperimentSpec, differing_factors, inspect_spec, plan_runs, project_definitions
from maef_api.experiments.factorial import describe_fraction, fraction_levels, parse_fraction
from maef_api.lint import lint_experiments
from test_api import PROFILE
from test_experiment_spec import BASE, make_project

ABLATE = {"skills": {"remove": ["skills/python-sandbox.md"]}}
INLINE = {"runtime": {"skills_mode": "inline"}}
OTHER_MODEL = {"runtime": {"model_profile": "other"}}


def factorial(**changes):
    data = {k: copy.deepcopy(v) for k, v in BASE.items() if k not in ("arms", "fixed")}
    data |= {
        "design": "factorial",
        "base": "tdd-engineer",
        "factors": {
            "skills": {"full": {}, "ablated": ABLATE},
            "mode": {"on-demand": {}, "inline": INLINE},
        },
    }
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def three_factors(**changes):
    factors = {
        "skills": {"full": {}, "ablated": ABLATE},
        "model": {"base": {}, "other": OTHER_MODEL},
        "mode": {"on-demand": {}, "inline": INLINE},
    }
    return factorial(factors=factors, **changes)


@pytest.fixture
def project(tmp_path):
    root = make_project(tmp_path)
    (root / "model-profiles" / "other.yaml").write_text(PROFILE.format(id="other", extra=""))
    return root


@pytest.fixture
def defs(project):
    return project_definitions(project)


def messages(data, defs):
    return [str(e) for e in inspect_spec(data, defs).errors]


# --- the product ---


def test_factorial_product_generates_named_arms_in_order(defs):
    result = inspect_spec(factorial(), defs)
    assert result.ok, result.errors
    assert [a.name for a in result.arms] == [
        "skills-full--mode-on-demand",
        "skills-full--mode-inline",
        "skills-ablated--mode-on-demand",
        "skills-ablated--mode-inline",
    ]
    assert result.spec is not None and result.spec.factorial_cells()["skills-ablated--mode-inline"] == {
        "skills": "ablated",
        "mode": "inline",
    }
    assert differing_factors(result.arms) == ["skills", "runtime_settings"]  # the mode factor sets skills_mode
    assert len(plan_runs(result.spec)) == 4 * 5 * 3 * 3


def test_factorial_three_levels_and_a_base_overlay(defs):
    factors = {
        "model": {"base": {}, "other": OTHER_MODEL, "third": {"runtime": {"model_profile": "local-default"}}},
        "mode": {"on-demand": {}, "inline": INLINE},
    }
    # the third level is the base profile again, so it is identical to the first: refused by the identical-arms rule
    third = {"model": {"base": {}, "other": OTHER_MODEL}, "mode": {"on-demand": {}, "inline": INLINE}}
    result = inspect_spec(factorial(factors=third, base_overrides={"tools": {"remove": ["run_command"]}}), defs)
    assert result.ok, result.errors
    assert len(result.arms) == 4
    assert all("run_command" not in a.factors["tools"] for a in result.arms)
    spec = ExperimentSpec.model_validate(factorial(factors=factors))
    assert len(spec.arms) == 6


def test_factorial_generated_arms_resolve_like_hand_written_arms(defs):
    generated = inspect_spec(factorial(), defs).arms
    by_hand = inspect_spec(
        {
            **factorial(),
            "design": "arms",
            "base": None,
            "factors": None,
            "arms": {
                "x": {"agent": "tdd-engineer", "overrides": ABLATE},
                "y": {"agent": "tdd-engineer", "overrides": {**ABLATE, **INLINE}},
            },
        },
        defs,
    ).arms
    by_name = {a.name: a for a in generated}
    assert by_name["skills-ablated--mode-on-demand"].fingerprint == by_hand[0].fingerprint
    assert by_name["skills-ablated--mode-inline"].fingerprint == by_hand[1].fingerprint


def test_factorial_spec_round_trips_through_its_own_dump():
    spec = ExperimentSpec.model_validate(factorial())
    again = ExperimentSpec.model_validate(spec.model_dump(mode="json", exclude_none=True))
    assert list(again.arms) == list(spec.arms)


# --- fractions ---


def test_factorial_fraction_two_to_the_three_minus_one_matches_the_known_answer():
    info = describe_fraction(["a", "b", "c"], "1/2")
    assert info.generators == ["C=AB"] and info.defining_relation == ["I=ABC"]
    assert info.resolution == "III" and info.runs == 4
    # A = BC, B = AC, C = AB
    assert info.alias_sets == [["a", "b:c"], ["b", "a:c"], ["c", "a:b"]]
    assert info.clear_effects == []
    assert sorted(fraction_levels(3, 1)) == [(0, 0, 1), (0, 1, 0), (1, 0, 0), (1, 1, 1)]  # C = A x B


def test_factorial_fraction_resolution_four_keeps_main_effects_clear():
    info = describe_fraction(["a", "b", "c", "d"], "1/2")
    assert info.generators == ["D=ABC"] and info.defining_relation == ["I=ABCD"] and info.resolution == "IV"
    assert info.clear_effects == ["a", "b", "c", "d"]
    assert info.alias_sets == [["a:b", "c:d"], ["a:c", "b:d"], ["a:d", "b:c"]]


def test_factorial_fraction_two_to_the_five_minus_two_has_the_textbook_defining_relation():
    info = describe_fraction(list("abcde"), "1/4")
    assert info.generators == ["D=AB", "E=AC"]
    assert info.defining_relation == ["I=ABD", "I=ACE", "I=BCDE"] and info.resolution == "III"


def test_factorial_fraction_parse():
    assert [parse_fraction(t) for t in ("1/2", "1/4", "1/8")] == [1, 2, 3]
    for bad in ("1/3", "2/4", "half", "1/1"):
        with pytest.raises(ValueError, match="power of two"):
            parse_fraction(bad)


def test_factorial_fraction_generates_the_half_fraction_arms_and_plans_them(defs):
    result = inspect_spec(three_factors(fraction="1/2"), defs)
    assert result.ok, result.errors
    assert [a.name for a in result.arms] == [
        "skills-full--model-base--mode-inline",
        "skills-full--model-other--mode-on-demand",
        "skills-ablated--model-base--mode-on-demand",
        "skills-ablated--model-other--mode-inline",
    ]
    assert set(differing_factors(result.arms)) == {"skills", "model_profile", "runtime_settings"}
    assert result.spec is not None and len(plan_runs(result.spec)) == 4 * 5 * 3 * 3


def test_factorial_plan_prints_the_fraction_with_generators_and_aliases(project, monkeypatch, capsys):
    path = project / "experiments" / "f.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(three_factors(fraction="1/2"), sort_keys=False))
    monkeypatch.setenv("MAEF_HOME", str(project))
    assert cli_main(["experiment", "plan", str(path)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "2^(3-1) design" in out and "generators: C=AB" in out and "resolution III" in out
    assert "skills = model:mode" in out
    assert cli_main(["experiment", "plan", str(path), "--json"]) == EXIT_OK
    value = json.loads(capsys.readouterr().out)
    assert value["design"]["fraction"]["defining_relation"] == ["I=ABC"]
    assert len(value["design"]["cells"]) == 4
    assert cli_main(["experiment", "estimate", str(path), "--json"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["design"]["fraction"]["generators"] == ["C=AB"]


# --- refusals ---


def test_factorial_refuses_factors_that_touch_the_same_field(defs):
    clash = {"mode": {"on-demand": {}, "inline": INLINE}, "other": {"x": {}, "y": INLINE}}
    found = messages(factorial(factors={"skills": {"full": {}, "ablated": ABLATE}, **clash}), defs)
    assert any("runtime.skills_mode" in m and "may change the same field" in m for m in found), found


def test_factorial_refuses_a_base_overlay_that_a_factor_also_sets(defs):
    found = messages(factorial(base_overrides=INLINE), defs)
    assert any("base_overrides" in m and "runtime.skills_mode" in m for m in found)


def test_factorial_refuses_two_factors_that_change_the_same_factor_of_the_agent(defs):
    # different fields (max_tokens, max_turns) but both are the agent's `budget`
    factors = {
        "tokens": {"high": {}, "low": {"budget": {"max_tokens": 100000}}},
        "turns": {"many": {}, "few": {"budget": {"max_turns": 5}}},
    }
    found = messages(factorial(factors=factors, budget_per_run=None), defs)
    assert any("factors tokens and turns both change budget" in m for m in found), found


def test_factorial_refuses_a_fraction_of_a_factor_with_three_levels(defs):
    factors = {
        "skills": {"full": {}, "ablated": ABLATE},
        "model": {"base": {}, "other": OTHER_MODEL, "third": {"runtime": {"harness": "other"}}},
        "mode": {"on-demand": {}, "inline": INLINE},
    }
    found = messages(factorial(factors=factors, fraction="1/2"), defs)
    assert any("fraction: " in m and "exactly 2 levels" in m and "model" in m for m in found)


def test_factorial_refuses_fewer_than_two_factors_or_levels(defs):
    one = {"skills": {"full": {}, "ablated": ABLATE}}
    assert any("at least 2 factors" in m for m in messages(factorial(factors=one), defs))
    few = {"skills": {"full": {}}, "mode": {"on-demand": {}, "inline": INLINE}}
    assert any("factors.skills" in m and "at least 2 levels" in m for m in messages(factorial(factors=few), defs))


def test_factorial_refuses_bad_names_unsupported_fractions_and_stray_fields(defs):
    bad = {"Skills_X": {"full": {}, "ablated": ABLATE}, "mode": {"on-demand": {}, "in--line": INLINE}}
    found = messages(factorial(factors=bad), defs)
    assert any("factors.Skills_X" in m and "slugs" in m for m in found)
    assert any("factors.mode.in--line" in m for m in found)
    assert any("no standard generators" in m for m in messages(factorial(fraction="1/2"), defs))  # 2 factors
    assert any("power of two" in m for m in messages(three_factors(fraction="1/3"), defs))
    assert any(m.startswith("base:") for m in messages(factorial(base=None), defs))
    extra = messages(factorial(arms={"a": {"agent": "tdd-engineer"}, "b": {"agent": "tdd-engineer@tight"}}), defs)
    assert any("remove `arms`" in m for m in extra)


def test_factorial_fields_are_refused_under_design_arms(defs):
    data = {**copy.deepcopy(BASE), "factors": factorial()["factors"]}
    assert any(m.startswith("factors: ") and "only apply to design: factorial" in m for m in messages(data, defs))
    assert inspect_spec({**copy.deepcopy(BASE), "design": "one_factor"}, defs).ok  # the old name still works


def test_factorial_design_arms_is_unchanged(defs):
    result = inspect_spec(BASE, defs)
    assert result.ok and [a.name for a in result.arms] == ["with-skill", "without-skill"]
    assert ExperimentSpec.model_validate(BASE).design == "arms"
    one = {**copy.deepcopy(BASE), "arms": {"a": {"agent": "tdd-engineer"}}}
    assert any(m.startswith("arms: ") for m in messages(one, defs))


# --- lint ---


def test_factorial_lint_accepts_a_good_spec_and_refuses_overlap(project):
    path = project / "experiments" / "f.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(factorial(), sort_keys=False))
    assert [f for f in lint_experiments(project) if f.path == "experiments/f.yaml"] == []
    path.write_text(yaml.safe_dump(factorial(base_overrides=INLINE), sort_keys=False))
    findings = [f for f in lint_experiments(project) if f.path == "experiments/f.yaml"]
    assert findings and all(f.severity == "error" for f in findings)
    assert any("runtime.skills_mode" in f.message for f in findings)


def test_factorial_cli_validate_refuses_overlap(project, monkeypatch, capsys):
    path = project / "experiments" / "f.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(factorial(base_overrides=INLINE), sort_keys=False))
    monkeypatch.setenv("MAEF_HOME", str(project))
    assert cli_main(["experiment", "validate", str(path)]) == EXIT_USAGE
    assert "runtime.skills_mode" in capsys.readouterr().err
