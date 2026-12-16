"""Code graders and a judge for task suites (B.4, maef#529): load-time checks, pinning, the judge on a scripted
offline model, and proof that python and command graders are dispatched to the container path and never run here."""

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from maef_api import main
from maef_api.adapters.base import ModelResponse
from maef_api.bench import code_graders, grade
from maef_api.bench.judge import Judge, VerdictError, parse_verdict
from maef_api.bench.suites import load_suite, project_suite, suite_ref, suite_warnings
from maef_api.experiments.cost import estimate, render
from maef_api.lint import lint_task_suites
from maef_api.manifest import verify
from maef_api.models import ModelEndpointProfile
from maef_api.sandbox import detect_sandbox
from test_experiment_cli import (
    PRICE_YAML,
    fake,  # noqa: F401  (the project and live API fixture)
)
from test_experiment_spec import PROFILE
from test_task_suites import suite_spec, write_suite, yes_no_cases

GOOD_PY = "def grade(output, case):\n    return {'passed': output.strip() == case['expected'], 'score': 0.5}\n"
JUDGE = {"type": "judge", "profile": "judge-model", "rubric": "rubric.md", "repeats": 1}


def add_judge_profile(root: Path, extra: str = "") -> bytes:
    (root / "model-profiles").mkdir(exist_ok=True)
    (root / "model-profiles" / "judge-model.yaml").write_text(PROFILE.format(id="judge-model", extra=extra))
    return (root / "model-profiles" / "judge-model.yaml").read_bytes()


def python_suite(root: Path, source=GOOD_PY, **grader) -> Path:
    d = write_suite(root, task={"grader": {"type": "python", "file": "grade.py", **grader}})
    (d / "grade.py").write_text(source)
    return d


def judge_suite(root: Path, **grader) -> Path:
    add_judge_profile(root)
    d = write_suite(root, task={"grader": {**JUDGE, **grader}}, cases=yes_no_cases())
    (d / "rubric.md").write_text("Pass when the answer says yes.\n")
    return d


def problems_of(directory: Path) -> str:
    suite, found = load_suite(directory)
    assert suite is None, "expected the suite to be refused"
    return "; ".join(f"{f}: {m}" for f, m in found)


class Scripted:
    """An offline judge model: replies from a list, counting tokens like a real adapter."""

    def __init__(self, replies, tokens=(100, 20), cost=None):
        self.replies, self.tokens, self.cost, self.calls = list(replies), tokens, cost, []

    def converse(
        self, *, system, messages, tools, max_output_tokens, timeout_seconds, settings=None, dropped=frozenset()
    ):
        self.calls.append((system, messages[0].text))
        reply = self.replies.pop(0) if self.replies else self.replies_default
        if isinstance(reply, Exception):
            raise reply
        return ModelResponse(
            text=reply,
            tool_calls=(),
            stop_reason="end_turn",
            input_tokens=self.tokens[0],
            output_tokens=self.tokens[1],
            cost_usd=self.cost,
        )

    replies_default = '{"passed": true}'


def profile_of(root: Path) -> ModelEndpointProfile:
    return ModelEndpointProfile.model_validate(
        yaml.safe_load((root / "model-profiles" / "judge-model.yaml").read_text())
    )


# --- load-time validation ---


def test_python_grader_loads_and_is_part_of_the_digest(tmp_path):
    d = python_suite(tmp_path)
    suite, found = load_suite(d)
    assert found == [] and suite.kind == "python" and not suite.grades_in_process
    before = suite.digest
    (d / "grade.py").write_text(GOOD_PY + "# edited\n")
    assert load_suite(d)[0].digest != before


@pytest.mark.parametrize("name", ["../outside.py", "/etc/passwd", "sub/../../x.py", "a\\b.py"])
def test_python_grader_file_outside_the_suite_is_refused(tmp_path, name):
    d = python_suite(tmp_path, file=name)
    (tmp_path / "tasks" / "outside.py").write_text(GOOD_PY)
    assert "must be a path inside the suite folder" in problems_of(d)


def test_python_grader_file_symlink_is_refused(tmp_path):
    d = python_suite(tmp_path)
    (d / "grade.py").unlink()
    (tmp_path / "real.py").write_text(GOOD_PY)
    (d / "grade.py").symlink_to(tmp_path / "real.py")
    assert "must not go through a link" in problems_of(d)
    (d / "grade.py").unlink()
    (d / "dir").symlink_to(tmp_path)
    d2 = write_suite(tmp_path, name="quiz2", task={"grader": {"type": "python", "file": "dir/real.py"}})
    (d2 / "dir").symlink_to(tmp_path)
    assert "must not go through a link" in problems_of(d2)


def test_python_grader_missing_file_missing_function_and_bad_source(tmp_path):
    d = python_suite(tmp_path)
    (d / "grade.py").unlink()
    assert "grade.py' is missing" in problems_of(d)
    (d / "grade.py").write_text("def other(output, case):\n    return {}\n")
    assert "defines no function named 'grade'" in problems_of(d)
    (d / "grade.py").write_text("def grade(:\n")
    assert "is not valid Python" in problems_of(d)
    (d / "grade.py").write_text("def grade(output):\n    return {}\n")
    assert "must accept (output, case)" in problems_of(d)
    (d / "grade.py").write_text("def check(a, b):\n    return {'passed': True}\n")
    d2 = python_suite(tmp_path / "p2", function="check")
    (d2 / "grade.py").write_text("def check(a, b):\n    return {'passed': True}\n")
    assert load_suite(d2)[1] == []


def test_loading_a_python_grader_never_runs_it(tmp_path):
    marker = tmp_path / "ran.marker"
    source = f"open({str(marker)!r}, 'w').write('imported on the host')\n" + GOOD_PY
    d = python_suite(tmp_path, source)
    suite, found = load_suite(d)
    assert found == []
    project_suite("quiz", tmp_path)
    lint_task_suites(tmp_path)
    v = suite.sample(0, 0)
    suite.hidden_cases(v)
    assert "imported on the host" in suite.grader_source(v)  # it is only embedded as text for the container
    with pytest.raises(RuntimeError, match="container"):
        suite.grade_run(v, tmp_path)
    assert not marker.exists()


def test_command_grader_needs_a_timeout_and_one_case_per_run(tmp_path):
    d = write_suite(tmp_path, task={"grader": {"type": "command", "run": "pytest -q", "timeout_s": 30}})
    assert load_suite(d)[1] == []
    d = write_suite(
        tmp_path, task={"grader": {"type": "command", "run": "pytest -q", "timeout_s": 30}, "cases_per_run": 2}
    )
    assert "cases_per_run must be 1" in problems_of(d)
    d = write_suite(tmp_path, task={"grader": {"type": "command", "run": "pytest -q"}})
    assert "timeout_s is required" in problems_of(d)
    d = write_suite(tmp_path, task={"grader": {"type": "command", "timeout_s": 5}})
    assert "grader.run is required" in problems_of(d)


def test_command_and_judge_cases_need_no_expected(tmp_path):
    d = write_suite(
        tmp_path,
        task={"grader": {"type": "command", "run": "python -m unittest", "timeout_s": 30}},
        cases=[{"question": "build x"}],
    )
    suite, found = load_suite(d)
    assert found == [] and suite.cases[0].expected is None
    row = suite.hidden_cases(suite.sample(0, 0))[0]
    assert row["kind"] == "command" and row["command"] == "python -m unittest" and row["timeout_s"] == 30


def test_judge_grader_checks_profile_rubric_and_repeats(tmp_path):
    d = write_suite(tmp_path, task={"grader": dict(JUDGE)}, cases=yes_no_cases())
    (d / "rubric.md").write_text("Be strict.")
    assert "no model profile 'judge-model'" in problems_of(d)
    add_judge_profile(tmp_path)
    assert load_suite(d)[1] == []
    (d / "rubric.md").unlink()
    assert "rubric.md' is missing" in problems_of(d)
    (d / "rubric.md").write_text("   \n")
    assert "the rubric is empty" in problems_of(d)
    (d / "rubric.md").write_text("ok")
    d = write_suite(tmp_path, task={"grader": {**JUDGE, "repeats": 0}}, cases=yes_no_cases())
    assert "repeats must be" in problems_of(d)
    d = write_suite(tmp_path, task={"grader": {**JUDGE, "rubric": "../rubric.md"}}, cases=yes_no_cases())
    assert "inside the suite folder" in problems_of(d)


def test_judge_suite_warns_about_cost_and_noise(tmp_path):
    d = judge_suite(tmp_path, repeats=3)
    suite, _ = load_suite(d)
    (warning,) = suite_warnings(suite)
    assert "costs money" in warning and "noisy" in warning and "3 repeats" in warning
    findings = [f for f in lint_task_suites(tmp_path) if f.severity == "warning"]
    assert len(findings) == 1 and "noisy" in findings[0].message
    assert [f for f in lint_task_suites(tmp_path) if f.severity == "error"] == []


def test_task_lint_cli_prints_the_judge_warning_and_succeeds(tmp_path, capsys):
    from maef_api import task_cli

    d = judge_suite(tmp_path)
    _directory, records, _suite = task_cli.lint(str(d))
    assert [r["severity"] for r in records] == ["warning"] and "noisy" in records[0]["message"]

    class Args:
        target, dir, json = str(d), None, False

    assert task_cli.cmd_lint(Args) == 0
    assert "warning:" in capsys.readouterr().out


# --- pinning ---


def test_suite_ref_pins_judge_profile_and_rubric_digests(tmp_path):
    d = judge_suite(tmp_path, repeats=2)
    raw = (tmp_path / "model-profiles" / "judge-model.yaml").read_bytes()
    ref = suite_ref("quiz", tmp_path)
    assert ref["judge"] == {
        "profile_id": "judge-model",
        "profile_digest": hashlib.sha256(raw).hexdigest(),
        "rubric_digest": "sha256:" + hashlib.sha256(b"Pass when the answer says yes.\n").hexdigest(),
        "repeats": 2,
    }
    (d / "rubric.md").write_text("Pass when the answer says no.\n")
    changed = suite_ref("quiz", tmp_path)
    assert changed["digest"] != ref["digest"] and changed["judge"]["rubric_digest"] != ref["judge"]["rubric_digest"]
    add_judge_profile(tmp_path, extra="max_retries: 1\n")
    assert suite_ref("quiz", tmp_path)["judge"]["profile_digest"] != ref["judge"]["profile_digest"]


def test_run_manifest_records_the_judge_pins(fake):  # noqa: F811
    judge_suite(fake.root)
    fake.api.adapter.text = "yes"
    code, _, err = fake.run(spec=suite_spec(fake, seeds=[0]), do_grade=False)
    assert code == 0, err
    run_id = fake.client.experiment_get(fake.only_experiment())["slots"][0]["run_id"]
    ref = next(a for a in fake.client.artifacts(run_id) if a["name"] == "run-manifest.json")
    manifest = json.loads(fake.client.download(ref["digest"]))
    task = manifest["conditions"]["task"]
    assert task["judge"]["profile_id"] == "judge-model" and task["judge"]["repeats"] == 1
    assert task["judge"]["rubric_digest"].startswith("sha256:") and len(task["judge"]["profile_digest"]) == 64
    assert verify(manifest)


# --- the judge on an offline model ---


def judge_of(root, replies, repeats=1, **kw):
    return Judge(Scripted(replies, **kw), profile_of(root), "Pass when yes.", repeats)


def cases(n=2):
    return [
        {"name": f"Q{i}", "case_id": f"c{i}", "expected": "yes", "case": {"question": f"q{i}"}} for i in range(1, n + 1)
    ]


def test_verdict_parsing():
    assert parse_verdict('{"passed": true, "score": 0.75, "reason": "ok"}') == (True, 0.75, "ok")
    assert parse_verdict('Sure:\n```json\n{"passed": false}\n```') == (False, 0.0, "")
    for bad in ("looks fine to me", '{"passed": "yes"}', '{"passed": true, "score": 2}', '{"score": 1}', "[1]"):
        with pytest.raises(VerdictError):
            parse_verdict(bad)


def test_judge_grades_a_single_case_and_records_usage(tmp_path):
    add_judge_profile(tmp_path, extra=PRICE_YAML)
    judge = judge_of(tmp_path, ['{"passed": true, "score": 0.9}'], tokens=(1000, 50))
    result = judge.grade("yes it is", cases(1))
    assert (result["passed"], result["failed"], result["total"], result["grading_errors"]) == (1, 0, 1, 0)
    assert result["score"] == pytest.approx(0.9)
    j = result["judge"]
    assert j["tokens_total"] == 1050 and j["calls"] == 1 and j["agreement"] is None
    assert j["cost_usd"] == pytest.approx((1000 * 3 + 50 * 15) / 1_000_000)
    _system, prompt = judge.adapter.calls[0]
    assert "Pass when yes." in prompt and "yes it is" in prompt and "q1" in prompt and "<answer>" in prompt


def test_judge_repeats_take_the_majority_and_report_agreement(tmp_path):
    add_judge_profile(tmp_path)
    replies = ['{"passed": true}', '{"passed": true}', '{"passed": false}'] + ['{"passed": false}'] * 3
    result = judge_of(tmp_path, replies, repeats=3).grade("Q1: a\nQ2: b", cases(2))
    assert (result["passed"], result["failed"]) == (1, 1)
    assert result["judge"]["calls"] == 6 and result["judge"]["agreement"] == pytest.approx((2 / 3 + 1) / 2)


def test_unparsable_verdict_and_call_failure_are_grading_errors_not_failures(tmp_path):
    add_judge_profile(tmp_path)
    result = judge_of(tmp_path, ["no idea", RuntimeError("boom sk-secret")]).grade("Q1: a\nQ2: b", cases(2))
    assert (result["passed"], result["failed"], result["grading_errors"]) == (0, 0, 2)
    reasons = [e["error"] for e in result["errors"]]
    assert "not JSON" in reasons[0] and reasons[1] == "the judge call failed: RuntimeError"
    assert "sk-secret" not in json.dumps(result)
    assert result["judge"]["tokens_total"] == 120  # the unparsable reply still cost tokens


def test_unanswered_question_fails_without_a_judge_call(tmp_path):
    add_judge_profile(tmp_path)
    judge = judge_of(tmp_path, ['{"passed": true}'])
    result = judge.grade("Q1: yes", cases(2))
    assert (result["passed"], result["failed"]) == (1, 1) and len(judge.adapter.calls) == 1


def test_judge_experiment_scores_judge_tokens_apart_from_the_agents(fake, monkeypatch):  # noqa: F811
    judge_suite(fake.root, repeats=2)
    fake.api.adapter.text = "yes"
    scripted = Scripted(['{"passed": true, "score": 1}', '{"passed": false, "score": 0}'] * 20, tokens=(70, 30))
    monkeypatch.setattr(main, "judge_adapter_factory", lambda _p: scripted)  # the server judges (maef#586)
    code, _out, err = fake.run(spec=suite_spec(fake, seeds=[0, 1]))
    assert code == 0, err
    assert fake.graded == []  # no container grader for a judge
    detail = fake.client.experiment_get(fake.only_experiment())
    run_id = detail["slots"][0]["run_id"]
    scores = {s["metric"]: s for s in fake.client.run_scores(run_id)}
    assert scores["judge_tokens_total"]["value"] == 200  # 2 repeats x (70 + 30)
    assert scores["judge_agreement"]["value"] == pytest.approx(0.5)
    assert scores["tokens_total"]["value"] != 200  # the agent's own tokens are unchanged
    assert scores["hidden_pass_rate"]["value"] is not None


def test_judge_with_an_unusable_model_stores_an_errored_grade(fake, monkeypatch):  # noqa: F811
    judge_suite(fake.root)
    fake.api.adapter.text = "yes"

    def refuse(_profile):
        raise RuntimeError("no key")

    monkeypatch.setattr(main, "judge_adapter_factory", refuse)
    code, _out, err = fake.run(spec=suite_spec(fake, seeds=[0]))
    assert code == 0 and "grading failed" in err and "RuntimeError" in err


def test_cost_estimate_includes_judge_calls(fake):  # noqa: F811
    judge_suite(fake.root)
    (fake.root / "model-profiles" / "local-default.yaml").write_text(
        PROFILE.format(id="local-default", extra=PRICE_YAML)
    )
    add_judge_profile(fake.root, extra=PRICE_YAML)
    from maef_api.experiments import project_definitions
    from maef_api.experiments.spec import load_spec_file

    defs = project_definitions(fake.root)
    checked = load_spec_file(suite_spec(fake, seeds=[0, 1]), defs)
    assert not checked.errors, checked.errors
    profiles = {a.name: defs.resolve(a.agent_ref).profile for a in checked.arms}
    est = estimate(checked.spec, checked.arms, profiles)
    assert est.judge_usd and est.judge_usd > 0 and est.total_usd is not None
    assert est.total_usd == pytest.approx(sum(a.usd for a in est.arms) + est.judge_usd)
    assert "judge model calls" in render(est) and any("noisy" in n for n in est.notes)


# --- python and command graders go to the container path ---


def test_python_grader_experiment_uses_the_container_grader_with_the_harness(fake, tmp_path):  # noqa: F811
    marker = tmp_path / "host-ran.marker"
    source = f"open({str(marker)!r}, 'w').write('x')\n" + GOOD_PY
    d = write_suite(fake.root, task={"grader": {"type": "python", "file": "grade.py"}}, cases=yes_no_cases())
    (d / "grade.py").write_text(source)
    fake.api.adapter.text = "yes"
    code, _, err = fake.run(spec=suite_spec(fake, seeds=[0]))
    assert code == 0, err
    assert len(fake.graded) >= 1
    assert not marker.exists()  # nothing imported or executed the grader file on the host
    suite = project_suite("quiz", fake.root)
    text = suite.grader_source(suite.sample(0, 0))
    assert "exec(compile(SRC" in text and "signal.setitimer" in text


def test_container_runner_stages_output_and_dispatches_a_command_grader(tmp_path, monkeypatch):
    calls = []

    class Done:
        returncode, stdout, stderr = 1, b"FAILED test_x\n1 failed", b""

    class Sandbox:
        runtime = "docker"

    def fake_run(args, **kw):
        calls.append((args, kw))
        return Done()

    monkeypatch.setattr(grade, "detect_sandbox", lambda: Sandbox())
    monkeypatch.setattr(grade.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(grade.subprocess, "run", fake_run)
    art = tmp_path / "art"
    (art / "pkg").mkdir(parents=True)
    (art / "pkg" / "mod.py").write_text("x = 1")
    (art / "output.md").write_text("done")
    row = {"name": "Q1", "case_id": "c1", "kind": "command", "command": "pytest -q", "timeout_s": 45, "expected": None}
    result = grade.run_grader("# stub", [row], art)
    args, kw = calls[0]
    assert "--network" in args and args[args.index("--network") + 1] == "none"
    assert "--read-only" in args and "all" in args and "no-new-privileges" in args
    assert args[-2:] == ["sh", "pytest -q"] or args[-1] == "pytest -q"
    assert "/grader/grade.py" not in args  # a command grader runs the command, not a script
    assert kw["timeout"] >= 45
    assert result["failed"] == 1 and result["passed"] == 0 and "exit 1" in result["errors"][0]["got"]


def test_command_result_mapping():
    row = {"name": "Q1", "case_id": "c", "command": "pytest -q", "timeout_s": 9}
    assert code_graders.command_result([row], 0, "ok") == {"passed": 1, "failed": 0, "total": 1, "errors": []}
    assert code_graders.command_result([row], 1, "boom")["failed"] == 1
    timed = code_graders.command_result([row], None, "", timed_out=True)
    assert timed["failed"] == 1 and "timed out after 9s" in timed["errors"][0]["got"]
    not_found = code_graders.command_result([row], 127, "sh: pytest: not found")
    assert not_found["total"] == 0 and "could not run" in not_found["error"]


def test_python_harness_source_is_valid_python_and_embeds_the_grader():
    text = code_graders.harness_source(GOOD_PY, "grade", 5)
    compile(text, "harness", "exec")
    assert "def split_answers" in text and "LIMIT = 5" in text


def test_hidden_cases_for_python_graders_carry_the_case_and_limit(tmp_path):
    d = python_suite(tmp_path, timeout_s=7)
    suite, _ = load_suite(d)
    row = suite.hidden_cases(suite.sample(0, 0))[0]
    assert row["kind"] == "python" and row["timeout_s"] == 7
    assert set(row["case"]) >= {"question", "id", "expected", "tags"}


# --- real container (make test-oci) ---

SANDBOX = detect_sandbox()
needs_runtime = [pytest.mark.oci, pytest.mark.skipif(SANDBOX is None, reason="no container runtime")]

PY_GRADER = """\
import time
def grade(output, case):
    if case['id'] == 'crash':
        raise ValueError('bad case')
    if case['id'] == 'slow':
        time.sleep(30)
    if case['id'] == 'bad':
        return 'not a dict'
    print('noise that must not reach the result line')
    return {'passed': output.strip() == case['expected'], 'score': 0.25, 'note': 'n'}
"""


def py_rows(ids, timeout=2):
    return [
        {
            "name": f"Q{i}",
            "case_id": c,
            "expected": "yes",
            "kind": "python",
            "timeout_s": timeout,
            "case": {"id": c, "expected": "yes", "tags": []},
        }
        for i, c in enumerate(ids, 1)
    ]


@pytest.mark.oci
@pytest.mark.skipif(SANDBOX is None, reason="no container runtime")
def test_oci_python_grader_runs_in_the_container_and_isolates_failures(tmp_path):
    art = tmp_path / "art"
    art.mkdir()
    ids = ["ok", "wrong", "crash", "slow", "bad", "unanswered"]
    (art / "output.md").write_text("Q1: yes\nQ2: no\nQ3: yes\nQ4: yes\nQ5: yes\n")
    source = code_graders.harness_source(PY_GRADER, "grade", 2)
    result = grade.run_grader(source, py_rows(ids), art)
    assert result.get("error") is None, result
    assert (result["passed"], result["failed"], result["grading_errors"]) == (1, 2, 3)
    by_case = {e["case"]: e for e in result["errors"]}
    assert "ValueError" in by_case["crash"]["error"] and "longer than 2s" in by_case["slow"]["error"]
    assert "not a dict" in by_case["bad"]["error"] and "unanswered" in by_case["unanswered"]["case"]
    assert result["score"] == pytest.approx((0.25 + 0.25 + 0.0) / 3)


@pytest.mark.oci
@pytest.mark.skipif(SANDBOX is None, reason="no container runtime")
def test_oci_grader_file_that_cannot_load_is_a_grading_error_not_a_crash(tmp_path):
    art = tmp_path / "art"
    art.mkdir()
    (art / "output.md").write_text("Q1: yes")
    result = grade.run_grader(code_graders.harness_source("def grade(:\n", "grade", 2), py_rows(["a"]), art)
    assert result["grading_errors"] == 1 and "failed to load" in result["errors"][0]["error"]


@pytest.mark.oci
@pytest.mark.skipif(SANDBOX is None, reason="no container runtime")
def test_oci_command_grader_runs_over_the_workspace_without_network(tmp_path):
    art = tmp_path / "art"
    (art / "pkg").mkdir(parents=True)
    (art / "output.md").write_text("done")
    (art / "pkg" / "test_ok.py").write_text(
        "import socket, unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n"
        "        with self.assertRaises(OSError):\n            socket.create_connection(('1.1.1.1', 53), timeout=2)\n"
    )

    def run(command, timeout=60):
        row = {"name": "Q1", "case_id": "c", "kind": "command", "command": command, "timeout_s": timeout}
        return grade.run_grader("# stub", [row], art)

    ok = run("python -m unittest pkg/test_ok.py")
    assert ok["passed"] == 1, ok
    failed = run("python -c 'import sys; sys.exit(3)'")
    assert failed["failed"] == 1 and "exit 3" in failed["errors"][0]["got"]
    assert run("sleep 20", timeout=2)["failed"] == 1  # a hung command is the agent's failure, and it is killed
    assert run("echo hi > /work/x")["failed"] == 1  # the workspace mount is read-only; edits go to a scratch copy
