"""Task suites from files (B.1, maef#526): format, built-in graders, seed mapping, `seeds: all`, lint, pinning."""

import copy
import json
import shutil
from pathlib import Path

import pytest
import yaml

from maef_api.bench import suites
from maef_api.bench import task_graders as tg
from maef_api.bench.suites import load_suite, resolve_family
from maef_api.experiments import ExperimentSpec, inspect_spec, plan_runs, project_definitions
from maef_api.lint import lint_task_suites
from maef_api.manifest import verify
from test_experiment_cli import fake as experiment_fake  # noqa: F401  (the project and live API fixture)
from test_experiment_cli import write_spec
from test_experiment_spec import BASE, make_project

REPO = Path(__file__).resolve().parents[1]
TASK = {"id": "quiz", "description": "A quiz.", "prompt": "Q: {question}", "grader": {"type": "exact"}}


def write_suite(root: Path, name="quiz", task=None, cases=None, raw_cases: str | None = None) -> Path:
    d = root / "tasks" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "task.yaml").write_text(yaml.safe_dump({**TASK, "id": name, **(task or {})}, sort_keys=False))
    if raw_cases is None:
        cases = cases if cases is not None else [{"question": f"q{i}", "expected": f"a{i}"} for i in range(10)]
        raw_cases = "".join(json.dumps(c) + "\n" for c in cases)
    (d / "cases.jsonl").write_text(raw_cases)
    return d


def problems(directory: Path) -> list[str]:
    suite, found = load_suite(directory)
    assert suite is None
    return [f"{f}: {m}" for f, m in found]


# --- graders ---


def test_task_suite_exact_normalises_whitespace_by_default_and_more_on_request():
    assert tg.grade_one("  New   Delhi \n", "New Delhi", {"type": "exact"})[0]
    assert not tg.grade_one("new delhi", "New Delhi", {"type": "exact"})[0]
    loose = {"type": "exact", "normalize": ["case", "whitespace", "punctuation"]}
    assert tg.grade_one("NEW  DELHI!", "New Delhi", loose)[0]
    assert not tg.grade_one("Delhi", "New Delhi", loose)[0]


def test_task_suite_contains_and_regex():
    assert tg.grade_one("It is Paris, of course", "Paris", {"type": "contains"})[0]
    assert not tg.grade_one("paris", "Paris", {"type": "contains"})[0]
    assert tg.grade_one("paris", "Paris", {"type": "contains", "ignore_case": True})[0]
    rx = {"type": "regex", "pattern": r"^\d{3}-\d{4}$", "flags": ["multiline"]}
    assert tg.grade_one("call\n555-1234\nnow", "", rx)[0] and not tg.grade_one("5551234", "", rx)[0]
    assert tg.grade_one("The answer is 42.", "42", {"type": "regex", "pattern": r"is {expected}\."})[0]
    assert tg.grade_one("42", "", {"type": "regex", "pattern": r"\d+", "mode": "fullmatch"})[0]
    assert not tg.grade_one("x42", "", {"type": "regex", "pattern": r"\d+", "mode": "fullmatch"})[0]


def test_task_suite_regex_guards_against_catastrophic_patterns():
    assert any("backtrack" in p for p in tg.check_options({"type": "regex", "pattern": "(a+)+$"}))
    assert any("longer" in p for p in tg.check_options({"type": "regex", "pattern": "a" * 201}))
    assert any("not a valid" in p for p in tg.check_options({"type": "regex", "pattern": "("}))
    assert tg.check_options({"type": "regex", "pattern": r"\d+\s*items?"}) == []
    # A long answer is cut before matching, so a match past the cap is not found.
    far = "x" * (tg.MAX_ANSWER_CHARS + 10) + "needle"
    assert not tg.grade_one(far, "", {"type": "regex", "pattern": "needle"})[0]


def test_task_suite_number_tolerances_and_extraction():
    assert tg.grade_one("3.14", 3.14159, {"type": "number", "abs_tol": 0.01})[0]
    assert not tg.grade_one("3.1", 3.14159, {"type": "number", "abs_tol": 0.01})[0]
    assert tg.grade_one("1,000", 1010, {"type": "number", "rel_tol": 0.02})[0]
    assert not tg.grade_one("1,000", 1100, {"type": "number", "rel_tol": 0.02})[0]
    assert not tg.grade_one("about 12", 12, {"type": "number"})[0]  # whole answer must be a number by default
    last = {"type": "number", "extract": "last_number"}
    assert tg.grade_one("I counted 3 apples and 4 pears, so the total is 7.", 7, last)[0]
    assert tg.grade_one("so -2.5e1 in the end", -25, last)[0]
    assert not tg.grade_one("no digits here", 7, last)[0]


def test_task_suite_choice_extracts_a_letter():
    c = {"type": "choice"}
    for answer in (
        "B",
        "b",
        "(B)",
        "B.",
        "The answer is B",
        "Answer: B",
        "I think... answer: (b)",
        "B) Paris\nbecause",
    ):
        assert tg.grade_one(answer, "B", c)[0], answer
    assert not tg.grade_one("The answer is C", "B", c)[0]
    assert tg.grade_one("A is wrong. The answer is D", "d", c)[0]
    assert not tg.grade_one("no idea", "B", c)[0]


def test_task_suite_json_fields_tolerates_a_fence_and_compares_listed_fields_only():
    g = {"type": "json_fields", "fields": ["name", "age", "address.city"]}
    want = {"name": "Ada", "age": 36, "address": {"city": "London", "zip": "x"}, "note": "ignored"}
    fenced = '```json\n{"name": "Ada", "age": 36, "address": {"city": "London"}, "extra": 1}\n```'
    assert tg.grade_one(fenced, want, g)[0]
    assert tg.grade_one('Sure! {"name": "Ada", "age": 36, "address": {"city": "London"}} Hope that helps', want, g)[0]
    bad, got = tg.grade_one('{"name": "Ada", "age": 37, "address": {"city": "London"}}', want, g)
    assert not bad and got == {"age": 37}
    assert not tg.grade_one("not json", want, g)[0]
    assert not tg.grade_one('{"name": "Ada", "age": true, "address": {"city": "London"}}', {**want, "age": 1}, g)[0]


def test_task_suite_grade_answers_has_the_container_result_shape():
    cases = [
        {"name": f"Q{i}", "case_id": f"c{i}", "expected": e, "grader": {"type": "exact"}}
        for i, e in ((1, "a"), (2, "b"), (3, "c"))
    ]
    result = tg.grade_answers("Q1: a\nQ2: wrong\nignored\nQ3: c", cases)
    assert result == {
        "passed": 2,
        "failed": 1,
        "total": 3,
        "errors": [{"case": "c2", "expected": "b", "got": "wrong\nignored"}],
    }
    assert tg.grade_answers("", cases)["failed"] == 3
    # One case per run: the whole reply is the answer, with or without a Q1 prefix being irrelevant.
    one = tg.grade_answers("a", cases[:1])
    assert one["passed"] == 1 and set(one) == {"passed", "failed", "total", "errors"}


def test_task_suite_grader_options_are_validated():
    assert tg.check_options({"type": "nope"})
    assert tg.check_options({"type": "exact", "normalize": ["shout"]})
    assert tg.check_options({"type": "exact", "pattern": "x"})  # an option of another grader
    assert tg.check_options({"type": "number", "abs_tol": -1})
    assert tg.check_options({"type": "json_fields"})
    assert tg.check_options({"type": "regex"})
    assert tg.check_options("exact")


# --- templates ---


def test_task_suite_templates_allow_only_plain_fields():
    assert suites.placeholders("a {x} b {{literal}} {y_1}") == ["x", "y_1"]
    for bad in ("{x.y}", "{x[0]}", "{x!r}", "{x:>5}", "{}", "{0}", "{"):
        with pytest.raises(ValueError):
            suites.placeholders(bad)
    assert suites.fill("{a} and {{b}} {c}", {"a": 1, "c": {"k": "v"}}) == '1 and {b} {"k": "v"}'


# --- loading, rendering and the seed mapping ---


def test_task_suite_loads_renders_and_hides_the_answer(tmp_path):
    d = write_suite(
        tmp_path, task={"instructions": "Be brief.", "answer_format": "One word.", "noise": ["Hmm. Q: {question}?!"]}
    )
    suite, found = load_suite(d)
    assert found == [] and suite is not None
    assert suite.noise_levels == (0, 1) and suite.digest.startswith("sha256:")
    v = suite.sample(3, 0)
    text = suite.render_task(v)
    case = suite._by_id[v.params["cases"][0]]
    assert case.fields["question"] in text and "Be brief." in text and "One word." in text
    assert case.expected not in text
    assert "Hmm." in suite.render_task(suite.sample(3, 1))
    (hidden,) = suite.hidden_cases(v)
    assert hidden["expected"] == case.expected and hidden["name"] == "Q1"
    with pytest.raises(ValueError):
        suite.sample(1, 5)


def test_task_suite_seed_mapping_is_stable_and_documented(tmp_path):
    d = write_suite(tmp_path)
    first, _ = load_suite(d)
    again, _ = load_suite(d)
    assert [first.case_ids_for(s) for s in range(25)] == [again.case_ids_for(s) for s in range(25)]
    # seed -> sorted-by-sha256 order[seed % n]: a pure function of "<suite id>:<case id>".
    import hashlib

    order = sorted((str(i + 1) for i in range(10)), key=lambda c: hashlib.sha256(f"quiz:{c}".encode()).hexdigest())
    assert [first.case_ids_for(s)[0] for s in range(12)] == [order[s % 10] for s in range(12)]
    assert sorted(first.case_ids_for(s)[0] for s in range(10)) == sorted(order)  # seeds 0..n-1 cover every case once
    assert first.sample(7, 0) == again.sample(7, 0)


GOLDEN_CAPITALS = [
    "c05",
    "c19",
    "c13",
    "c14",
    "c03",
]  # sha256("capitals:<id>") order; changing it breaks pinned experiments


def test_task_suite_golden_mapping_for_the_capitals_example():
    suite, found = load_suite(REPO / "examples" / "tasks" / "capitals")
    assert found == [] and suite is not None and len(suite.cases) == 20
    assert [suite.case_ids_for(s)[0] for s in range(5)] == GOLDEN_CAPITALS


def test_task_suite_cases_per_run_takes_consecutive_cases_and_wraps(tmp_path):
    suite, _ = load_suite(write_suite(tmp_path, task={"cases_per_run": 4}))
    assert suite.cases_per_run == 4 and suite.seed_count == 3  # ceil(10 / 4)
    runs = [suite.case_ids_for(s) for s in range(3)]
    assert all(len(set(r)) == 4 for r in runs)
    assert len({c for r in runs for c in r}) == 10  # every case is used; the last run wraps to the first cases
    text = suite.render_task(suite.sample(0, 0))
    assert "Q1: <answer>" in text and "## Q4" in text
    assert [h["name"] for h in suite.hidden_cases(suite.sample(0, 0))] == ["Q1", "Q2", "Q3", "Q4"]


# --- lint ---


def test_task_suite_lint_reports_file_and_line(tmp_path):
    raw = (
        '{"question": "ok", "expected": "a"}\nnot json\n{"question": "x"}\n[1]\n'
        '{"question": "ok", "expected": "b", "id": "1"}\n'
    )
    write_suite(tmp_path, raw_cases=raw)
    msgs = [str(f) for f in lint_task_suites(tmp_path)]
    assert any("cases.jsonl: line 2: not valid JSON" in m for m in msgs)
    assert any("line 3: `expected` is missing" in m for m in msgs)
    assert any("line 4: each line must be a JSON object" in m for m in msgs)
    assert any("line 5: duplicate id '1'" in m for m in msgs)


def test_task_suite_lint_checks_the_task_and_its_grader(tmp_path):
    write_suite(tmp_path, "a", task={"prompt": "Q: {missing}"})
    write_suite(tmp_path, "b", task={"grader": {"type": "regex"}})
    write_suite(tmp_path, "c", cases=[])
    write_suite(tmp_path, "d", task={"prompt": "{expected}"})
    write_suite(tmp_path, "e", task={"prompt": "{x.y}"})
    write_suite(tmp_path, "f", task={"grader": {"type": "number"}})
    write_suite(tmp_path, "g", task={"cases_per_run": 50})
    write_suite(tmp_path, "h", task={"surprise": 1})
    by = {}
    for f in lint_task_suites(tmp_path):
        by.setdefault(f.path.split("/")[1], []).append(str(f))
    assert "no field 'missing'" in " ".join(by["a"]) and "line 1" in " ".join(by["a"])
    assert "grader.pattern is required" in " ".join(by["b"])
    assert "no cases" in " ".join(by["c"])
    assert "would show the agent the answer" in " ".join(by["d"])
    assert "plain {name} placeholders" in " ".join(by["e"])
    assert "must be a number" in " ".join(by["f"])
    assert "cases_per_run 50 is more than" in " ".join(by["g"])
    assert "surprise" in " ".join(by["h"])


def test_task_suite_lint_id_must_match_the_folder_and_pass_clean(tmp_path):
    d = write_suite(tmp_path)
    assert lint_task_suites(tmp_path) == []
    (d / "task.yaml").write_text(yaml.safe_dump({**TASK, "id": "other"}))
    assert any("must equal the folder name" in str(f) for f in lint_task_suites(tmp_path))


def test_task_suite_example_capitals_is_clean():
    assert lint_task_suites(REPO / "examples") == []


def test_task_suite_refuses_paths_that_escape_and_links(tmp_path):
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"question": "q", "expected": "a"}\n')
    d = write_suite(tmp_path)
    (d / "cases.jsonl").unlink()
    (d / "cases.jsonl").symlink_to(outside)
    assert any("not a link" in p for p in problems(d))
    link = tmp_path / "tasks" / "linked"
    link.symlink_to(d, target_is_directory=True)
    assert any(f.path == "tasks/linked" and "link" in f.message for f in lint_task_suites(tmp_path))
    # A family id is a folder name: nothing with a separator or dots ever reaches the filesystem.
    for bad in ("../quiz", "a/b", "..", "Quiz", ""):
        assert suites.project_suite(bad, tmp_path) is None


def test_task_suite_size_caps(tmp_path, monkeypatch):
    d = write_suite(tmp_path)
    monkeypatch.setattr(suites, "MAX_CASES_BYTES", 50)
    assert any("too large" in p for p in problems(d))
    monkeypatch.setattr(suites, "MAX_CASES_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(suites, "MAX_CASES", 5)
    assert any("more than 5 cases" in p for p in problems(d))
    monkeypatch.setattr(suites, "MAX_CASES", 100_000)
    monkeypatch.setattr(suites, "MAX_TASK_BYTES", 10)
    assert any("task.yaml is too large" in p for p in problems(d))


def test_task_suite_cases_file_cap_is_ten_mib_and_a_hundred_thousand_cases():
    assert suites.MAX_CASES_BYTES == 10 * 1024 * 1024 and suites.MAX_CASES == 100_000


# --- discovery and experiment specs ---


@pytest.fixture(name="fake")
def _fake(request):
    return request.getfixturevalue("experiment_fake")


def spec_for(family, **task):
    data = copy.deepcopy(BASE)
    data["task"] = {"family": family, "noise_levels": [0], "seeds": "all", **task}
    return data


def test_task_suite_is_registered_beside_the_builtin_families(tmp_path):
    write_suite(tmp_path)
    assert resolve_family("quiz", tmp_path).id == "quiz"
    assert resolve_family("bowling", tmp_path).id == "bowling"
    assert resolve_family("nothing", tmp_path) is None
    assert suites.known_family_ids(tmp_path)[-1] == "quiz"


def test_task_suite_id_clash_with_a_builtin_family_is_refused(tmp_path):
    project = make_project(tmp_path)
    write_suite(project, "bowling")
    result = inspect_spec(spec_for("bowling", seeds=[1]), project_definitions(project))
    assert any("built-in task family" in str(e) for e in result.errors)
    assert any("built-in task family" in str(f) for f in lint_task_suites(project))


def test_task_suite_seeds_all_expands_to_one_seed_per_case(tmp_path):
    project = make_project(tmp_path)
    write_suite(project)
    defs = project_definitions(project)
    result = inspect_spec(spec_for("quiz"), defs)
    assert result.errors == [] and result.spec is not None
    assert result.spec.planned_seeds() == list(range(10))
    plan = plan_runs(result.spec)
    assert len(plan) == 10 * 1 * 3 * 2  # seeds x noise x repeats x arms
    chosen = {resolve_family("quiz", project).case_ids_for(p.seed)[0] for p in plan}
    assert len(chosen) == 10  # every case is run
    as_map = spec_for("quiz")
    as_map["task"]["seeds"] = {"all": True}
    assert inspect_spec(as_map, defs).errors == []


def test_task_suite_seeds_all_with_cases_per_run(tmp_path):
    project = make_project(tmp_path)
    write_suite(project, task={"cases_per_run": 4})
    result = inspect_spec(spec_for("quiz"), project_definitions(project))
    assert result.spec.planned_seeds() == [0, 1, 2]


def test_task_suite_seeds_all_with_a_split_keeps_the_seeds_in_that_split(tmp_path):
    from maef_api.experiments import splits as sp

    project = make_project(tmp_path)
    write_suite(project, cases=[{"question": f"q{i}", "expected": "x"} for i in range(60)])
    defs = project_definitions(project)
    data = spec_for("quiz")
    data["split"] = "validation"
    result = inspect_spec(data, defs)
    assert result.errors == []
    seeds = result.spec.planned_seeds()
    assert seeds and seeds == [s for s in range(60) if sp.split_of("quiz", s) == "validation"]
    assert all(p.split == "validation" for p in plan_runs(result.spec))
    # With no split the family-wide hash rule is unchanged.
    assert sp.split_of("quiz", 5) == sp.split_of("quiz", 5, None)


def test_task_suite_seeds_all_needs_a_suite_and_a_valid_suite(tmp_path):
    project = make_project(tmp_path)
    defs = project_definitions(project)
    assert any("`all` needs a task suite" in str(e) for e in inspect_spec(spec_for("bowling"), defs).errors)
    assert any("unknown family" in str(e) for e in inspect_spec(spec_for("quiz"), defs).errors)
    write_suite(project, raw_cases="oops\n")
    errors = inspect_spec(spec_for("quiz"), defs).errors
    assert any("task suite quiz is invalid" in str(e) and "line 1" in str(e) for e in errors)
    assert ExperimentSpec.model_validate(spec_for("bowling", seeds=[1, 2])).task.seed_list() == [1, 2]


def test_task_suite_noise_levels_follow_the_noise_templates(tmp_path):
    project = make_project(tmp_path)
    write_suite(project, task={"noise": ["Q (noisy): {question}"]})
    data = spec_for("quiz", noise_levels=[0, 1, 2])
    errors = inspect_spec(data, project_definitions(project)).errors
    assert len(errors) == 1 and "does not support noise level 2" in str(errors[0])


# --- end to end ---


def suite_spec(fake, **task):
    data = {
        **BASE,
        "id": "suite-e2e",
        "task": {"family": "quiz", "noise_levels": [0], "seeds": "all", **task},
        "repeats": 1,
        "metrics": ["hidden_pass_rate", "tokens_total"],
    }
    path = fake.root / "experiments" / "suite.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def yes_no_cases():
    return [{"question": f"q{i}", "expected": "yes" if i < 6 else "no"} for i in range(10)]


def test_task_suite_experiment_runs_grades_in_process_and_reports(fake):
    write_suite(fake.root, cases=yes_no_cases())
    fake.api.adapter.text = "yes"
    code, _out, err = fake.run(spec=suite_spec(fake))
    assert code == 0, err
    assert fake.graded == []  # the container grader was never asked: file suites grade in-process
    exp_id = fake.only_experiment()
    detail = fake.client.experiment_get(exp_id)
    assert len(detail["slots"]) == 20 and {s["run_status"] for s in detail["slots"]} == {"succeeded"}
    report = fake.client.experiment_report(exp_id)
    for arm in report["arms"].values():
        assert arm["hidden_pass_rate"]["n_obs"] == 10 and arm["hidden_pass_rate"]["mean"] == pytest.approx(0.6)


def test_task_suite_run_manifest_pins_the_suite_digest(fake):
    d = write_suite(fake.root, cases=yes_no_cases())
    fake.api.adapter.text = "yes"
    code, _, err = fake.run(spec=suite_spec(fake, seeds=[0]), do_grade=False)
    assert code == 0, err
    suite, _ = load_suite(d)
    exp_id = fake.only_experiment()
    run_id = fake.client.experiment_get(exp_id)["slots"][0]["run_id"]
    ref = next(a for a in fake.client.artifacts(run_id) if a["name"] == "run-manifest.json")
    manifest = json.loads(fake.client.download(ref["digest"]))
    assert manifest["conditions"]["task"] == {"suite": "quiz", "digest": suite.digest, "cases": 10, "cases_per_run": 1}
    assert "task" in manifest["sections"] and verify(manifest)


def test_task_suite_builtin_family_manifest_has_no_task_section(fake):
    code, _, err = fake.run(spec=write_spec(fake.root), do_grade=False)
    assert code == 0, err
    run_id = fake.client.experiment_get(fake.only_experiment())["slots"][0]["run_id"]
    ref = next(a for a in fake.client.artifacts(run_id) if a["name"] == "run-manifest.json")
    manifest = json.loads(fake.client.download(ref["digest"]))
    assert "task" not in manifest["conditions"] and "task" not in manifest["sections"]


def test_task_suite_cases_per_run_experiment_grades_every_question(fake):
    write_suite(fake.root, task={"cases_per_run": 5}, cases=yes_no_cases())
    fake.api.adapter.text = "Q1: yes\nQ2: yes\nQ3: yes\nQ4: yes\nQ5: yes"
    code, _, err = fake.run(spec=suite_spec(fake))
    assert code == 0, err
    report = fake.client.experiment_report(fake.only_experiment())
    arm = next(iter(report["arms"].values()))
    assert arm["hidden_pass_rate"]["n_obs"] == 2 and 0 < arm["hidden_pass_rate"]["mean"] < 1


def test_task_suite_capitals_example_lints_and_runs_end_to_end(fake):
    shutil.copytree(REPO / "examples" / "tasks" / "capitals", fake.root / "tasks" / "capitals")
    assert lint_task_suites(fake.root) == []
    fake.api.adapter.text = "Paris"  # right for one case only: the pass rate sits strictly between 0 and 1
    path = suite_spec(fake)
    data = yaml.safe_load(path.read_text())
    data["task"]["family"] = "capitals"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    code, _, err = fake.run(spec=path)
    assert code == 0, err
    report = fake.client.experiment_report(fake.only_experiment())
    for arm in report["arms"].values():
        assert arm["hidden_pass_rate"]["n_obs"] == 20 and 0 < arm["hidden_pass_rate"]["mean"] < 0.2
