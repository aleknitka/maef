"""`maef task` (B.2, maef#527): new, lint, preview, import."""

import json
import re
from pathlib import Path

import pytest

from maef_api import cli
from maef_api.bench.task_graders import BUILTIN_TYPES


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("MAEF_HOME", str(tmp_path))
    return tmp_path


def run(capsys, *argv):
    code = cli.main(["task", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.parametrize("grader", BUILTIN_TYPES)
def test_new_passes_lint(proj, capsys, grader):
    code, out, _ = run(capsys, "new", "my-quiz", "--grader", grader)
    assert code == 0
    assert (proj / "tasks/my-quiz/task.yaml").read_text().count("#") > 3
    assert len((proj / "tasks/my-quiz/cases.jsonl").read_text().splitlines()) == 3
    code, out, _ = run(capsys, "lint", "my-quiz")
    assert code == 0, out
    code, out, _ = run(capsys, "preview", "my-quiz")
    assert code == 0, out


def test_new_refusals(proj, capsys):
    assert run(capsys, "new", "quiz")[0] == 0
    code, _, err = run(capsys, "new", "quiz")
    assert code == 1 and "already exists" in err
    code, _, err = run(capsys, "new", "Bad_Id")
    assert code == 1 and "not a valid task id" in err
    code, _, err = run(capsys, "new", "bowling")
    assert code == 1 and "built-in" in err
    assert not (proj / "tasks/bowling").exists()


def test_lint_reports_lines_and_json(proj, capsys):
    run(capsys, "new", "quiz")
    cases = proj / "tasks/quiz/cases.jsonl"
    cases.write_text(
        '{"id": "a", "question": "q1", "expected": "x"}\n'
        '{"id": "a", "question": "q2", "expected": "y"}\n'
        '{"id": "c", "question": "q3", "expected": ""}\n'
        '{"id": "d", "expected": "z"}\n'
        "not json\n"
    )
    code, out, _ = run(capsys, "lint", "quiz")
    assert code == 1
    for needle in (
        "cases.jsonl:2: duplicate id",
        "cases.jsonl:3: `expected` is empty",
        "cases.jsonl:4: no field 'question'",
        "cases.jsonl:5: not valid JSON",
    ):
        assert needle in out
    assert "fix:" in out
    code, out, _ = run(capsys, "lint", "quiz", "--json")
    data = json.loads(out)
    assert code == 1 and not data["ok"]
    assert {p["line"] for p in data["problems"]} >= {2, 3, 4, 5}


def test_lint_task_yaml_problems(proj, capsys):
    run(capsys, "new", "quiz")
    y = proj / "tasks/quiz/task.yaml"
    good = y.read_text()
    y.write_text(good.replace("type: exact", "type: exact\n  bogus: 1"))
    code, out, _ = run(capsys, "lint", "quiz")
    assert code == 1 and "bogus" in out and "task.yaml" in out
    y.write_text(good.replace("\nprompt: ", "\nprompt: '{nope} {expected}' #", 1))
    code, out, _ = run(capsys, "lint", "quiz")
    assert code == 1 and "{expected}" in out and "cases.jsonl:1: no field 'nope'" in out


def test_lint_clean_path_and_size_cap(proj, capsys, monkeypatch):
    run(capsys, "new", "quiz")
    assert run(capsys, "lint", str(proj / "tasks/quiz"))[0] == 0
    monkeypatch.setattr("maef_api.bench.suites.MAX_CASES_BYTES", 10)
    code, out, _ = run(capsys, "lint", "quiz")
    assert code == 1 and "too large" in out


def test_preview_never_leaks_expected(proj, capsys):
    run(capsys, "new", "quiz")
    code, out, _ = run(capsys, "preview", "quiz", "--seed", "3")
    assert code == 0 and "split " in out
    prompt = out.split("===== TASK TEXT")[1].split("===== END TASK TEXT")[0]
    expected = out.split("===== EXPECTED")[1]
    assert "Q1" in expected
    answers = [json.loads(line)["expected"] for line in (proj / "tasks/quiz/cases.jsonl").read_text().splitlines()]
    assert not any(a in prompt for a in answers)
    assert any(a in expected for a in answers)
    assert run(capsys, "preview", "quiz", "--noise", "2")[0] == 1


def test_import_csv(proj, capsys):
    f = proj / "data.csv"
    f.write_text(
        "key,country,answer,topic\nk1,France,Paris,geo;eu\nk2,Japan,Tokyo,geo\nk3,Peru,Lima,\n", encoding="utf-8"
    )
    code, out, _ = run(
        capsys, "import", "caps", str(f), "--input", "country", "--expected", "answer", "--id", "key", "--tags", "topic"
    )
    assert code == 0 and "lint: ok" in out
    rows = [json.loads(x) for x in (proj / "tasks/caps/cases.jsonl").read_text().splitlines()]
    assert rows[0] == {"id": "k1", "country": "France", "expected": "Paris", "tags": ["geo", "eu"]}
    assert "{country}" in (proj / "tasks/caps/task.yaml").read_text()
    code, _, err = run(capsys, "import", "caps", str(f), "--input", "country", "--expected", "answer")
    assert code == 1 and "--force" in err
    assert run(capsys, "import", "caps", str(f), "--input", "country", "--expected", "answer", "--force")[0] == 0


def test_import_jsonl_and_semicolon(proj, capsys):
    j = proj / "d.jsonl"
    j.write_text('{"q": "1+1", "a": 2}\n{"q": "2+2", "a": 4}\n')
    assert run(capsys, "import", "sums", str(j), "--input", "q", "--expected", "a", "--grader", "number")[0] == 0
    s = proj / "d.csv"
    s.write_text("q;a\nx;y\n")
    assert run(capsys, "import", "semi", str(s), "--input", "q", "--expected", "a", "--delimiter", ";")[0] == 0


def test_import_refusals(proj, capsys):
    f = proj / "d.csv"
    f.write_text("my col,a\nx,y\n,\n")
    code, _, err = run(capsys, "import", "t1", str(f), "--input", "my col", "--expected", "a")
    assert code == 1 and "cannot be a prompt field" in err
    f.write_text("q,a\nx,y\nz,\n")
    code, _, err = run(capsys, "import", "t1", str(f), "--input", "q", "--expected", "a")
    assert code == 1 and "row 2" in err
    code, _, err = run(capsys, "import", "t1", "https://example.com/d.csv", "--input", "q", "--expected", "a")
    assert code == 1 and "local files only" in err
    code, _, err = run(capsys, "import", "t1", str(f), "--input", "q", "--expected", "nope")
    assert code == 1 and "not in the file" in err
    code, _, err = run(capsys, "import", "bowling", str(f), "--input", "q", "--expected", "a")
    assert code == 1 and "built-in" in err
    assert not (Path(proj) / "tasks/t1").exists()


# --- python, command and judge graders (B.4b, maef#585) ---

CODE = ("python", "command", "judge")


def _profile(proj, name="judge-model"):
    """A valid model profile, made from the shipped demo example, under a new id."""
    example = next(Path(__file__).resolve().parent.parent.glob("examples/model-profiles/*.yaml"))
    d = proj / "model-profiles"
    d.mkdir(exist_ok=True)
    text = example.read_text()
    (d / f"{name}.yaml").write_text(re.sub(r"(?m)^id: .*$", f"id: {name}", text, count=1))


def test_new_python_and_command_pass_lint_and_preview(proj, capsys):
    for grader in ("python", "command"):
        code, out, _ = run(capsys, "new", f"t-{grader}", "--grader", grader)
        assert code == 0, out
        code, out, _ = run(capsys, "lint", f"t-{grader}")
        assert code == 0 and "warning" not in out, out
        code, out, _ = run(capsys, "preview", f"t-{grader}")
        assert code == 0, out


def test_new_judge_with_and_without_profile(proj, capsys):
    code, out, _ = run(capsys, "new", "j1", "--grader", "judge")
    assert code == 0 and "you must set grader.profile" in out and "judging costs money" in out and "is noisy" in out
    assert (proj / "tasks/j1/rubric.md").read_text().count("Pass only if") == 1
    code, out, _ = run(capsys, "lint", "j1")
    assert code == 1 and "set-your-profile" in out
    assert out.count("no model profile") == 1  # the only problem is the placeholder profile
    _profile(proj)
    code, out, _ = run(capsys, "new", "j2", "--grader", "judge")
    assert code == 0 and "'judge-model'" in out and "you must set" not in out
    code, out, _ = run(capsys, "lint", "j2")
    assert code == 0 and "costs money" in out, out  # a warning, not a problem
    assert run(capsys, "preview", "j2")[0] == 0


def test_python_scaffold_grade_function(proj, capsys):
    import ast

    run(capsys, "new", "py", "--grader", "python")
    d = proj / "tasks/py"
    tree = ast.parse((d / "grade.py").read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
    assert fn.name == "grade" and [a.arg for a in fn.args.args] == ["output", "case"]
    assert {k.value for r in ast.walk(fn) if isinstance(r, ast.Dict) for k in r.keys} >= {"passed", "score", "note"}
    # our own template string, not user code: run it on the three sample cases
    from maef_api.task_cli import _GRADE_PY

    ns: dict = {}
    exec(_GRADE_PY, ns)  # noqa: S102
    cases = [json.loads(x) for x in (d / "cases.jsonl").read_text().splitlines()]
    assert len(cases) == 3
    for c in cases:
        assert ns["grade"](f"It is {c['expected']}.", c)["passed"] is True
        assert ns["grade"]("no idea", c)["passed"] is False


def test_command_scaffold_one_case_default_image(proj, capsys):
    import yaml

    run(capsys, "new", "cmd", "--grader", "command")
    task = yaml.safe_load((proj / "tasks/cmd/task.yaml").read_text())
    assert task["cases_per_run"] == 1 and "image" not in task["grader"]
    assert "unittest" in task["grader"]["run"] and "pytest" not in task["grader"]["run"]
    assert "image:" in (proj / "tasks/cmd/task.yaml").read_text()  # the commented pointer to a custom image
    assert len((proj / "tasks/cmd/cases.jsonl").read_text().splitlines()) == 1


def test_import_python_and_judge(proj, capsys):
    f = proj / "d.jsonl"
    f.write_text('{"q": "Capital of France?", "a": "Paris"}\n{"q": "Capital of Peru?", "a": "Lima"}\n')
    code, out, _ = run(capsys, "import", "imp-py", str(f), "--input", "q", "--expected", "a", "--grader", "python")
    assert code == 0 and "lint: ok" in out, out
    assert "def grade(output, case)" in (proj / "tasks/imp-py/grade.py").read_text()
    code, out, _ = run(capsys, "import", "imp-j", str(f), "--input", "q", "--expected", "a", "--grader", "judge")
    assert code == 1 and "set-your-profile" in out and "costs money" in out
    assert (proj / "tasks/imp-j/rubric.md").is_file()
    _profile(proj)
    code, out, _ = run(
        capsys, "import", "imp-j", str(f), "--input", "q", "--expected", "a", "--grader", "judge", "--force"
    )
    assert code == 0 and "lint: ok" in out, out


def test_import_command_refused(proj, capsys):
    f = proj / "d.jsonl"
    f.write_text('{"q": "x", "a": "y"}\n')
    code, _, err = run(capsys, "import", "imp-c", str(f), "--input", "q", "--expected", "a", "--grader", "command")
    assert code == 1 and "cannot be imported" in err and not (proj / "tasks/imp-c").exists()
