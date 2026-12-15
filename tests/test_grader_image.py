"""A per-suite grading image for `python` and `command` graders (B.4a, maef#584)."""

from types import SimpleNamespace

import pytest

from maef_api import manifest
from maef_api.bench import grade
from maef_api.bench.suites import load_suite, suite_ref
from maef_api.definitions import TaskSuitePin
from maef_api.lint import lint_task_suites
from test_task_graders_code import JUDGE, add_judge_profile, problems_of, python_suite
from test_task_suites import write_suite, yes_no_cases

DIGEST = "registry.example/graders/py@sha256:" + "ab" * 32
OTHER = "registry.example/graders/py@sha256:" + "cd" * 32
CMD = {"type": "command", "run": "pytest -q", "timeout_s": 30}


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    monkeypatch.delenv("MAEF_ALLOW_UNPINNED_IMAGES", raising=False)


def test_pinned_image_loads_for_python_and_command(tmp_path):
    suite, found = load_suite(python_suite(tmp_path, image=DIGEST))
    assert found == [] and suite.grader_image == DIGEST
    d = write_suite(tmp_path, name="cmd", task={"grader": {**CMD, "image": DIGEST}})
    assert load_suite(d)[1] == []


def test_unpinned_image_is_refused_with_a_fix_hint_unless_allowed(tmp_path, monkeypatch):
    d = python_suite(tmp_path, image="python:3.12-slim")
    msg = problems_of(d)
    assert "not pinned by digest" in msg and "Fix:" in msg and "MAEF_ALLOW_UNPINNED_IMAGES" in msg
    monkeypatch.setenv("MAEF_ALLOW_UNPINNED_IMAGES", "1")
    assert load_suite(d)[1] == []


def test_lint_reports_the_unpinned_image(tmp_path):
    python_suite(tmp_path, image="python:3.12-slim")
    found = lint_task_suites(tmp_path)
    assert any("not pinned by digest" in f.message and "Fix:" in f.message for f in found)


def test_image_is_refused_for_builtin_and_judge_graders(tmp_path):
    d = write_suite(tmp_path, task={"grader": {"type": "exact", "image": DIGEST}})
    assert "'image' is not valid for type exact" in problems_of(d)
    add_judge_profile(tmp_path)
    d = write_suite(tmp_path, name="j", task={"grader": {**JUDGE, "image": DIGEST}}, cases=yes_no_cases())
    (d / "rubric.md").write_text("x\n")
    assert "'image' is not valid for type judge" in problems_of(d)


def test_image_is_in_the_digest_and_the_manifest(tmp_path):
    plain = load_suite(python_suite(tmp_path))[0]
    assert "grader_image" not in suite_ref("quiz", tmp_path)
    a = load_suite(python_suite(tmp_path, image=DIGEST))[0]
    ref = suite_ref("quiz", tmp_path)
    assert ref["grader_image"] == DIGEST
    b = load_suite(python_suite(tmp_path, image=OTHER))[0]
    assert len({plain.digest, a.digest, b.digest}) == 3
    cond = manifest._task(SimpleNamespace(task_suite=TaskSuitePin(**ref)))
    assert cond.grader_image == DIGEST
    assert cond.model_dump(mode="json")["grader_image"] == DIGEST
    assert "grader_image" not in manifest._task(
        SimpleNamespace(task_suite=TaskSuitePin(id="q", digest="d", cases=1))
    ).model_dump(mode="json")


class _Done:
    returncode, stdout, stderr = 0, b'{"passed": 1, "failed": 0}\n', b""


def _argv(monkeypatch, tmp_path, cases):
    seen = {}
    monkeypatch.setattr(grade, "detect_sandbox", lambda: SimpleNamespace(runtime="docker"))
    monkeypatch.setattr(grade.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(grade.subprocess, "run", lambda args, **kw: seen.update(args=args) or _Done())
    art = tmp_path / "art"
    art.mkdir(exist_ok=True)
    grade.run_grader("print(1)", cases, art)
    return seen["args"]


@pytest.mark.parametrize("kind", ["python", "command"])
def test_run_grader_uses_the_custom_image_and_keeps_every_hardening_flag(monkeypatch, tmp_path, kind):
    row = {"name": "Q1", "case_id": "c", "kind": kind, "timeout_s": 5, "command": "pytest -q"}
    custom = _argv(monkeypatch, tmp_path, [{**row, "grader": {"type": kind, "image": DIGEST}}])
    default = _argv(monkeypatch, tmp_path, [{**row, "grader": {"type": kind}}])
    assert DIGEST in custom and DIGEST not in default
    i = custom.index(DIGEST)
    for flag, value in [
        ("--network", "none"),
        ("--cap-drop", "all"),
        ("--security-opt", "no-new-privileges"),
        ("--user", "65534:65534"),
        ("--memory", "256m"),
        ("--pids-limit", "64"),
    ]:
        assert custom[custom.index(flag) + 1] == value
    assert "--read-only" in custom and any(a.startswith("/tmp:size=") for a in custom)

    # nothing but the image, the container name and the temp mounts differs from the default image's argv
    def shape(argv, image):
        return ["-" if x.startswith("maef-grade-") or ":/" in x else x for x in argv if x != image]

    assert shape(custom, DIGEST) == shape(default, grade._image())
    assert custom[i + 1 :] == default[default.index(grade._image()) + 1 :]


def test_run_grader_refuses_an_unpinned_image_at_run_time(monkeypatch, tmp_path):
    row = {
        "name": "Q1",
        "case_id": "c",
        "kind": "python",
        "timeout_s": 5,
        "grader": {"type": "python", "image": "python:3.12"},
    }
    monkeypatch.setattr(grade, "detect_sandbox", lambda: SimpleNamespace(runtime="docker"))
    monkeypatch.setattr(grade.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(grade.subprocess, "run", lambda *a, **k: pytest.fail("must not run"))
    (tmp_path / "a").mkdir()
    out = grade.run_grader("x", [row], tmp_path / "a")
    assert "not pinned by digest" in out["error"]


def test_missing_python3_is_a_grading_error_not_a_failure():
    out = grade.parse_output("", "exec: python3: not found", 127, 1)
    assert "error" in out and "python3" in out["error"] and out["passed"] == 0 and out["failed"] == 0
