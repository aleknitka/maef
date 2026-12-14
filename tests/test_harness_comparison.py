"""H.6: the committed harness-comparison specs prove their arms differ only in the harness.

`fixed:` lists every factor but `harness`, so an arm that also changes a model setting, a skill, the budget or
anything else is refused with the field named. Nothing here calls a model."""

import copy
import shutil

import pytest
import yaml

from maef_api.experiments import differing_factors, inspect_spec, plan_runs, project_definitions
from maef_api.lint import lint_experiments
from test_experiment_spec import REPO, make_project

EXAMPLES = REPO / "experiments" / "examples"
SPECS = ("harness-comparison", "harness-comparison-pilot")


@pytest.fixture
def project(tmp_path):
    root = make_project(tmp_path)
    shutil.copy(REPO / "examples" / "model-profiles" / "openrouter-harness.yaml", root / "model-profiles")
    return root


def load(name):
    return yaml.safe_load((EXAMPLES / f"{name}.yaml").read_text())


@pytest.mark.parametrize("name", SPECS)
def test_committed_spec_differs_only_in_the_harness(project, name):
    result = inspect_spec(load(name), project_definitions(project))
    assert result.ok, result.errors
    assert list(result.spec.arms) == ["maef", "deepagents", "strands"]
    assert differing_factors(result.arms) == ["harness"]
    assert {a.factors["harness"]["name"] for a in result.arms} == {"maef", "deepagents", "strands"}
    assert len({a.profile_digest for a in result.arms}) == 1
    assert result.spec.split == "validation" and "harness" not in result.spec.fixed
    assert not [f for f in lint_experiments(project) if f.path.endswith(f"{name}.yaml") and f.severity == "error"]


def test_pilot_is_nine_runs_and_the_full_spec_135(project):
    defs = project_definitions(project)
    pilot, full = (inspect_spec(load(n), defs) for n in ("harness-comparison-pilot", "harness-comparison"))
    assert len(plan_runs(pilot.spec)) == 3 * 1 * 3 * 1 == 9
    assert len(plan_runs(full.spec)) == 3 * 5 * 3 * 3 == 135


def test_an_arm_that_also_changes_temperature_is_refused_with_the_field_named(project):
    data = copy.deepcopy(load("harness-comparison-pilot"))
    data["arms"]["deepagents"]["overrides"]["runtime"]["model"] = {"temperature": 0.9}
    result = inspect_spec(data, project_definitions(project))
    messages = [str(e) for e in result.errors]
    assert any("runtime_settings is fixed but differs" in m and "model.temperature" in m for m in messages), messages


@pytest.mark.parametrize(
    ("arm_change", "factor"),
    [
        ({"skills": {"remove": ["skills/python-sandbox.md"]}}, "skills"),
        ({"budget": {"max_turns": 5}}, "budget"),
        ({"runtime": {"skills_mode": "inline"}}, "runtime_settings"),
    ],
)
def test_any_other_difference_is_refused(project, arm_change, factor):
    data = copy.deepcopy(load("harness-comparison-pilot"))
    overrides = data["arms"]["strands"]["overrides"]
    for key, value in arm_change.items():
        overrides[key] = {**overrides.get(key, {}), **value}
    messages = [str(e) for e in inspect_spec(data, project_definitions(project)).errors]
    assert any(f"factor {factor} is fixed but differs" in m for m in messages), messages
