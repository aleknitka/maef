"""Experiment spec: schema, validation against the project's definitions, planning, CLI and lint."""

import copy
import json
import shutil
from pathlib import Path

import pytest
import yaml

from maef_api.cli import EXIT_OK, EXIT_USAGE
from maef_api.cli import main as cli_main
from maef_api.experiments import (
    ExperimentSpec,
    differing_factors,
    inspect_spec,
    plan_runs,
    project_definitions,
    validate_spec,
)
from maef_api.experiments import splits as sp
from maef_api.lint import lint_experiments, lint_repo
from maef_api.schemas import check_schemas
from test_api import PROFILE

REPO = Path(__file__).resolve().parents[1]

EXTRA_VARIANTS = {
    "same-budget": {"budget": {"max_tokens": 600000}},  # equals the base: differs only in name
    "tight": {"budget": {"max_tokens": 100000}},
    "widens": {"tools": {"add": ["no_such_tool"]}},
    "other-instructions": {"instructions": "skills/python-sandbox.md"},
}

BASE = {
    "schema_version": "maef.dev/v1alpha1",
    "id": "skill-test",
    "question": "Does the skill help?",
    "arms": {
        "with-skill": {"agent": "tdd-engineer"},
        "without-skill": {"agent": "tdd-engineer@no-python-skill"},
    },
    "fixed": ["model_profile", "sandbox_profile", "tools", "budget", "instructions"],
    "task": {"family": "bowling", "noise_levels": [0, 1, 2], "seeds": {"start": 1, "count": 5}},
    "repeats": 3,
    "metrics": ["hidden_pass_rate", "tokens_total"],
}


def make_project(tmp_path: Path, extra_variants: bool = True, profile: bool = True) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    for name in ("agents", "sandbox-profiles", "mcp-servers"):
        shutil.copytree(REPO / name, root / name)
    if profile:
        (root / "model-profiles").mkdir()
        (root / "model-profiles" / "local-default.yaml").write_text(PROFILE.format(id="local-default", extra=""))
    if extra_variants:
        path = root / "agents" / "tdd-engineer" / "agent.yaml"
        data = yaml.safe_load(path.read_text())
        data["variants"].update(copy.deepcopy(EXTRA_VARIANTS))
        path.write_text(yaml.safe_dump(data, sort_keys=False))
    return root


@pytest.fixture
def project(tmp_path):
    return make_project(tmp_path)


@pytest.fixture
def defs(project):
    return project_definitions(project)


def spec(**changes):
    data = copy.deepcopy(BASE)
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def errors_of(data, defs):
    return {e.path: e.message for e in validate_spec(data, defs)}


# --- valid ---


def test_valid_spec_returns_resolved_arms(defs):
    result = inspect_spec(BASE, defs)
    assert result.ok and result.spec is not None
    assert [a.name for a in result.arms] == ["with-skill", "without-skill"]
    first, second = result.arms
    assert first.fingerprint != second.fingerprint
    assert first.definition_digest != second.definition_digest
    assert first.budget == second.budget
    assert set(first.factors) >= {"agent", "skills", "budget", "model_profile"}


def test_differing_factors_for_the_ablation(defs):
    assert differing_factors(inspect_spec(BASE, defs).arms) == ["skills"]


def test_seeds_expand_from_a_range_or_a_list():
    assert ExperimentSpec.model_validate(BASE).task.seed_list() == [1, 2, 3, 4, 5]
    listed = spec(task={"family": "bowling", "noise_levels": [0], "seeds": [7, 3]})
    assert ExperimentSpec.model_validate(listed).task.seed_list() == [7, 3]


# --- pydantic refusals ---


@pytest.mark.parametrize(
    ("changes", "path"),
    [
        ({"id": "Bad_ID"}, "id"),
        ({"question": ""}, "question"),
        ({"arms": {"a": {"agent": "tdd-engineer"}}}, "arms"),
        ({"arms": {"Bad_Name": {"agent": "x"}, "b": {"agent": "y"}}}, "arms"),
        ({"repeats": 0}, "repeats"),
        ({"task": {"family": "bowling", "noise_levels": [0], "seeds": [1, -1]}}, "task.seeds.1"),
        ({"task": {"family": "bowling", "noise_levels": [0], "seeds": [1, 1]}}, "task.seeds"),
        ({"task": {"family": "bowling", "noise_levels": [0], "seeds": {"start": 0, "count": 0}}}, "task.seeds.count"),
        ({"task": {"family": "bowling", "noise_levels": [], "seeds": [1]}}, "task.noise_levels"),
        ({"metrics": []}, "metrics"),
        ({"metrics": ["ok", "Bad-Name"]}, "metrics.1"),
        ({"metrics": ["a", "a"]}, "metrics"),
        ({"ceiling_usd": 0}, "ceiling_usd"),
        ({"unknown_key": 1}, "unknown_key"),
        ({"splits": {"dev": [1, 2], "test": [2, 3]}}, "splits"),
        ({"splits": {"holdout": [1]}}, "splits.holdout.[key]"),
    ],
)
def test_schema_refusals_have_a_path(defs, changes, path):
    assert path in errors_of(spec(**changes), defs)


def test_factorial_without_its_fields_is_refused(defs):
    errs = errors_of(spec(design="factorial", arms=None), defs)
    assert "base" in errs and "factors" in errs


def test_task_refusals(defs):
    errs = errors_of(spec(task={"family": "chess", "noise_levels": [0], "seeds": [1, 2]}), defs)
    assert "unknown family" in errs["task.family"]
    errs = errors_of(spec(task={"family": "bowling", "noise_levels": [0, 0, 5], "seeds": [1, 2]}), defs)
    assert "duplicate" in errs["task.noise_levels.1"]
    assert "does not support noise level 5" in errs["task.noise_levels.2"]


def test_split_seed_must_be_one_of_the_seeds(defs):
    errs = errors_of(spec(splits={"dev": [1, 2], "test": [4, 99]}), defs)
    assert list(errs) == ["splits.test.1"]


# --- resolving arms ---


def test_unknown_agent_and_variant(defs):
    data = spec(arms={"a": {"agent": "no-such-agent"}, "b": {"agent": "tdd-engineer@nope"}, "c": {"agent": "x@Bad!"}})
    errs = errors_of(data, defs)
    assert "Unknown agent" in errs["arms.a.agent"]
    assert "no variant 'nope'" in errs["arms.b.agent"]
    assert "arms.c.agent" in errs


def test_variant_that_widens_is_refused_at_the_arm(defs):
    errs = errors_of(spec(arms={"a": {"agent": "tdd-engineer"}, "b": {"agent": "tdd-engineer@widens"}}), defs)
    assert "widens" in errs["arms.b.agent"]


def test_override_that_widens_is_refused(defs):
    arms = {
        "a": {"agent": "tdd-engineer"},
        "b": {"agent": "tdd-engineer@tight", "overrides": {"budget": {"max_tokens": 200000}}},
    }
    errs = errors_of(spec(arms=arms, fixed=[]), defs)
    assert "widens" in errs["arms.b.overrides"]


def test_override_is_applied_after_the_named_variant(defs):
    arms = {
        "a": {"agent": "tdd-engineer"},
        "b": {"agent": "tdd-engineer@no-python-skill", "overrides": {"tools": ["read_agent_file"]}},
    }
    result = inspect_spec(spec(arms=arms, fixed=[]), defs)
    assert result.ok, result.errors
    assert set(differing_factors(result.arms)) == {"skills", "tools"}


def test_override_can_change_instructions_and_is_repinned(defs):
    arms = {
        "a": {"agent": "tdd-engineer"},
        "b": {"agent": "tdd-engineer", "overrides": {"instructions": "skills/python-sandbox.md"}},
    }
    result = inspect_spec(spec(arms=arms, fixed=[]), defs)
    assert result.ok, result.errors
    assert differing_factors(result.arms) == ["instructions"]


def test_override_naming_a_missing_file_is_an_error(defs):
    arms = {"a": {"agent": "tdd-engineer"}, "b": {"agent": "tdd-engineer", "overrides": {"instructions": "nope.md"}}}
    assert "missing" in errors_of(spec(arms=arms, fixed=[]), defs)["arms.b.overrides"]


def test_a_spec_that_cannot_be_pinned_is_an_error(tmp_path):
    defs = project_definitions(make_project(tmp_path, profile=False))
    errs = validate_spec(BASE, defs)
    assert {e.path for e in errs} == {"arms.with-skill.agent", "arms.without-skill.agent"}
    assert all(e.code == "missing_model_profiles" for e in errs)


# --- identical arms ---


def test_same_agent_twice_is_identical(defs):
    arms = {"a": {"agent": "tdd-engineer"}, "b": {"agent": "tdd-engineer"}}
    assert "identical" in errors_of(spec(arms=arms, fixed=[]), defs)["arms"]


def test_a_variant_that_differs_only_in_name_is_identical(defs):
    arms = {"a": {"agent": "tdd-engineer"}, "b": {"agent": "tdd-engineer@same-budget"}}
    result = inspect_spec(spec(arms=arms, fixed=[]), defs)
    assert "arms a and b are identical" in result.errors[0].message
    assert result.errors[0].path == "arms"


# --- fixed factors and budget ---


def test_fixed_factor_that_differs_is_refused(defs):
    errs = errors_of(spec(fixed=["skills", "instructions"]), defs)
    assert errs == {"fixed.0": "factor skills is fixed but differs between arms with-skill and without-skill"}


def test_unknown_factor_name_is_refused(defs):
    assert "unknown factor" in errors_of(spec(fixed=["colour"]), defs)["fixed.0"]


def test_budget_must_be_the_same_for_every_arm(defs):
    arms = {"a": {"agent": "tdd-engineer"}, "b": {"agent": "tdd-engineer@tight"}}
    errs = errors_of(spec(arms=arms, fixed=[]), defs)
    assert "must be the same for every arm" in errs["budget_per_run"]
    assert "600000" in errs["budget_per_run"] and "100000" in errs["budget_per_run"]


def test_budget_per_run_fixes_a_budget_difference(defs):
    arms = {"a": {"agent": "tdd-engineer"}, "b": {"agent": "tdd-engineer@tight"}}
    data = spec(arms=arms, fixed=["budget"], budget_per_run={"max_tokens": 50000})
    result = inspect_spec(data, defs)
    assert result.ok, result.errors
    assert {a.budget.max_tokens for a in result.arms} == {50000}


def test_all_errors_are_reported_in_one_call(defs):
    data = spec(
        arms={"a": {"agent": "ghost"}, "b": {"agent": "tdd-engineer@nope"}},
        fixed=["colour"],
        task={"family": "bowling", "noise_levels": [9], "seeds": [1]},
    )
    paths = set(errors_of(data, defs))
    assert paths == {"arms.a.agent", "arms.b.agent", "fixed.0", "task.noise_levels.0"}


# --- plan ---


def test_plan_count_and_documented_order(defs):
    s = ExperimentSpec.model_validate(BASE)
    runs = plan_runs(s)
    assert len(runs) == 2 * 5 * 3 * 3
    assert [(r.seed, r.noise, r.repeat, r.arm) for r in runs[:7]] == [
        (1, 0, 1, "with-skill"),
        (1, 0, 1, "without-skill"),
        (1, 0, 2, "with-skill"),
        (1, 0, 2, "without-skill"),
        (1, 0, 3, "with-skill"),
        (1, 0, 3, "without-skill"),
        (1, 1, 1, "with-skill"),
    ]
    assert plan_runs(s) == runs
    assert runs[-1].seed == 5 and runs[-1].noise == 2 and runs[-1].repeat == 3


def test_plan_assigns_splits():
    s = ExperimentSpec.model_validate(spec(splits={"dev": [1, 2], "test": [5]}))
    split_by_seed = {r.seed: r.split for r in plan_runs(s)}
    # listed seeds take their list; the rest use the hash rule (maef#450), so every seed has one split
    assert split_by_seed[1] == split_by_seed[2] == "dev" and split_by_seed[5] == "test"
    assert split_by_seed[3] == sp.split_of("bowling", 3) and split_by_seed[4] == sp.split_of("bowling", 4)


# --- CLI ---


@pytest.fixture
def cli_project(project, monkeypatch):
    monkeypatch.setenv("MAEF_HOME", str(project))
    path = project / "experiments" / "x.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(BASE, sort_keys=False))
    return path


def test_cli_validate_ok(cli_project, capsys):
    assert cli_main(["experiment", "validate", str(cli_project)]) == EXIT_OK
    assert capsys.readouterr().out.strip().startswith("ok: skill-test (2 arms, 90 runs; splits: ")


def test_cli_validate_lists_errors_on_stderr_and_exits_2(cli_project, capsys):
    cli_project.write_text(yaml.safe_dump(spec(fixed=["skills"], repeats=0), sort_keys=False))
    assert cli_main(["experiment", "validate", str(cli_project)]) == EXIT_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "repeats: " in captured.err

    cli_project.write_text(yaml.safe_dump(spec(fixed=["skills"]), sort_keys=False))
    assert cli_main(["experiment", "validate", str(cli_project)]) == EXIT_USAGE
    assert "fixed.0: factor skills is fixed but differs" in capsys.readouterr().err


def test_cli_validate_unreadable_file_exits_2(cli_project, capsys):
    assert cli_main(["experiment", "validate", str(cli_project.parent / "missing.yaml")]) == EXIT_USAGE
    assert capsys.readouterr().err


def test_cli_plan_text(cli_project, capsys):
    assert cli_main(["experiment", "plan", str(cli_project)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "question: Does the skill help?" in out
    assert "with-skill: tdd-engineer" in out and "without-skill: tdd-engineer@no-python-skill" in out
    assert "factors under test: skills" in out
    assert "runs: 90" in out
    assert f"with-skill 1 0 1 {sp.split_of('bowling', 1)}" in out and "splits (runs):" in out


def test_cli_plan_json(cli_project, capsys):
    assert cli_main(["experiment", "plan", str(cli_project), "--json"]) == EXIT_OK
    value = json.loads(capsys.readouterr().out)
    assert set(value) == {"id", "question", "arms", "differing_factors", "runs", "count", "split_counts"}
    assert value["count"] == len(value["runs"]) == 90
    assert value["differing_factors"] == ["skills"]
    assert value["arms"]["without-skill"] == "tdd-engineer@no-python-skill"
    assert value["runs"][0] == {
        "arm": "with-skill",
        "seed": 1,
        "noise": 0,
        "repeat": 1,
        "split": sp.split_of("bowling", 1),
    }


def test_cli_plan_invalid_exits_2(cli_project, capsys):
    cli_project.write_text(yaml.safe_dump(spec(repeats=0), sort_keys=False))
    assert cli_main(["experiment", "plan", str(cli_project), "--json"]) == EXIT_USAGE
    assert capsys.readouterr().out == ""


# --- lint ---


def test_lint_reports_a_bad_spec_under_experiments(cli_project, project):
    cli_project.write_text(yaml.safe_dump(spec(fixed=["skills"], repeats=0), sort_keys=False))
    findings = [f for f in lint_experiments(project) if f.path == "experiments/x.yaml"]
    assert {f.severity for f in findings} == {"error"}
    messages = {f.message for f in findings}
    assert "repeats: Input should be greater than or equal to 1" in messages


def test_lint_reports_arm_errors_with_their_path(cli_project, project):
    cli_project.write_text(yaml.safe_dump(spec(fixed=["skills"]), sort_keys=False))
    findings = lint_experiments(project)
    assert any(
        f.path == "experiments/x.yaml" and f.severity == "error" and f.message.startswith("fixed.0: ") for f in findings
    )


def test_lint_leaves_a_valid_spec_alone(cli_project, project):
    assert not [f for f in lint_experiments(project) if f.path.startswith("experiments/")]


def test_lint_treats_missing_model_profiles_as_a_warning(tmp_path):
    project = make_project(tmp_path, profile=False)
    (project / "experiments").mkdir()
    (project / "experiments" / "x.yaml").write_text(yaml.safe_dump(BASE, sort_keys=False))
    findings = [f for f in lint_experiments(project) if f.path == "experiments/x.yaml"]
    assert findings and {f.severity for f in findings} == {"warning"}
    assert "Model profile not found" in findings[0].message


def test_lint_repo_itself_does_not_read_experiments(cli_project, project):
    cli_project.write_text(yaml.safe_dump(spec(repeats=0), sort_keys=False))
    assert not [f for f in lint_repo(project) if f.path.startswith("experiments")]
    assert lint_experiments(project)


def test_lint_without_an_experiments_folder_has_no_findings(project):
    assert lint_experiments(project) == []


def test_cli_lint_includes_experiments(cli_project, project, monkeypatch, capsys):
    monkeypatch.chdir(project)
    cli_project.write_text(yaml.safe_dump(spec(repeats=0), sort_keys=False))
    assert cli_main(["lint"]) == 1
    assert "experiments/x.yaml: repeats: " in capsys.readouterr().out


# --- committed example and schema ---


def test_committed_example_validates_in_a_project_copy(tmp_path, monkeypatch, capsys):
    project = make_project(tmp_path, extra_variants=False)
    shutil.copytree(REPO / "experiments", project / "experiments")
    for profile in (REPO / "examples" / "model-profiles").glob("openrouter-*.yaml"):
        shutil.copy(profile, project / "model-profiles")  # the reasoning-effort and harness examples name these
    monkeypatch.setenv("MAEF_HOME", str(project))
    example = project / "experiments" / "examples" / "skill-ablation.yaml"
    assert cli_main(["experiment", "validate", str(example)]) == EXIT_OK
    assert capsys.readouterr().out.strip().startswith("ok: skill-ablation (2 arms, 90 runs; splits: ")
    result = inspect_spec(yaml.safe_load(example.read_text()), project_definitions(project))
    assert differing_factors(result.arms) == ["skills"]
    assert not [f for f in lint_experiments(project) if f.path.startswith("experiments/")]


def test_experiment_schema_is_exported():
    assert "experiment-spec" not in check_schemas()


def test_a_plugin_ablation_with_fixed_skills_and_mcp_lints_clean(tmp_path):
    """2.9: a plugin's skills and MCP servers are the `plugins` factor, not the skills/mcp_servers ones."""
    from maef_api.sandbox import EGRESS_PROXY_IMAGE

    root = make_project(tmp_path)
    (root / "mcp-servers" / "quiet.yaml").write_text(
        "schema_version: maef.dev/v1alpha1\nid: quiet\nversion: 1.0.0\ntransport: stdio\n"
        f"image: {EGRESS_PROXY_IMAGE}\ncommand: [python, -c, pass]\nnetwork: none\npermission: read-only\n"
    )
    bundle = root / "plugins" / "bundle"
    for folder in (bundle / ".claude-plugin", bundle / "skills" / "extra", bundle / "mcp-servers"):
        folder.mkdir(parents=True)
    (bundle / "component.yaml").write_text("kind: plugin\nname: bundle\nversion: 1.0.0\ndescription: Bundle.\n")
    (bundle / ".claude-plugin" / "plugin.json").write_text('{"name": "bundle"}')
    (bundle / "skills" / "extra" / "SKILL.md").write_text("---\nname: extra\ndescription: Extra.\n---\nCheck twice.\n")
    (bundle / "mcp-servers" / "quiet.yaml").write_text((root / "mcp-servers" / "quiet.yaml").read_text())
    path = root / "agents" / "tdd-engineer" / "agent.yaml"
    data = yaml.safe_load(path.read_text())
    data["components"] = ["plugin/bundle@1.0.0"]
    data["variants"]["plugin-off"] = {"components": {"remove": ["plugin/bundle@1.0.0"]}}
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    defs = project_definitions(root)
    arms = {"with-plugin": {"agent": "tdd-engineer"}, "without-plugin": {"agent": "tdd-engineer@plugin-off"}}
    assert errors_of(spec(arms=arms, fixed=["instructions", "skills", "mcp_servers"]), defs) == {}
    # the difference is attributed to plugins, so fixing plugins is refused
    assert "plugins" in errors_of(spec(arms=arms, fixed=["plugins"]), defs)["fixed.0"]
