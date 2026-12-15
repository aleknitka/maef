"""Code graders for task suites (maef#529): a `python` grade function and a `command` run over the agent's workspace.

Neither runs in this process. The suite's `grade.py` is only parsed here (`ast`, never imported or exec'd) to check
that the named function exists; its source then travels to the hardened, network-less container of `grade.run_grader`
(the one the bowling grader uses), embedded in the harness script below, and runs there. A `command` grader is a shell
command run in the same container over a copy of the agent's files. What crosses the boundary into the container:
the grader source, the cases (inputs and `expected`), the agent's `output.md` and its files, read-only. What comes
back: one JSON result line on stdout, parsed with `json.loads`; nothing else is trusted or executed.
"""

import ast
import inspect
import json
import os
import shutil
from pathlib import Path

from .task_graders import _QUESTION, MAX_ANSWER_CHARS, MAX_REPORTED_ERRORS, split_answers

MAX_GRADER_BYTES = 256 * 1024
MAX_RUBRIC_BYTES = 64 * 1024
MAX_OUTPUT_TAIL = 400
NOT_FOUND_EXIT = (125, 126, 127)  # the runtime could not start the command, or the shell did not find it


def read_suite_file(directory: Path, name: str, cap: int, label: str) -> tuple[bytes | None, str | None]:
    """A file named by task.yaml, inside the suite folder: a relative path with no `..`, no absolute part, and no
    link anywhere along it (a link could lead out of the folder). `(bytes, None)` or `(None, problem)`."""
    parts = Path(name).parts
    if not parts or Path(name).is_absolute() or ".." in parts or "\\" in name or "\0" in name:
        return None, f"{label}: {name!r} must be a path inside the suite folder"
    current = directory
    for part in parts:
        current = current / part
        if current.is_symlink():
            return None, f"{label}: {name!r} must not go through a link"
    try:
        current.resolve().relative_to(directory.resolve())
    except ValueError:
        return None, f"{label}: {name!r} is outside the suite folder"
    if not current.exists():
        return None, f"{label}: {name!r} is missing"
    if not current.is_file():
        return None, f"{label}: {name!r} must be a regular file"
    size = current.stat().st_size
    if size > cap:
        return None, f"{label}: {name!r} is too large ({size} bytes; limit {cap})"
    try:
        return current.read_bytes(), None
    except OSError as exc:
        return None, f"{label}: {name!r} cannot be read: {exc.strerror}"


def check_python_source(source: bytes, function: str, label: str) -> list[str]:
    """Problems with a grade file, found by parsing it only: it must be UTF-8 Python that defines `function` at the
    top level taking two arguments. Nothing is imported or executed."""
    try:
        tree = ast.parse(source.decode("utf-8"))
    except UnicodeDecodeError:
        return [f"{label} is not valid UTF-8"]
    except (SyntaxError, ValueError) as exc:
        return [f"{label} is not valid Python: {str(exc)[:100]}"]
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function:
            a = node.args
            positional = len(a.posonlyargs) + len(a.args)
            if isinstance(node, ast.AsyncFunctionDef):
                return [f"{label}: function {function!r} must not be async"]
            if (positional < 2 and not a.vararg) or positional - len(a.defaults) > 2:
                return [f"{label}: function {function!r} must accept (output, case)"]
            return []
    return [f"{label} defines no function named {function!r}"]


# The script run in the container as /grader/grade.py. {split_answers} is this module's own function, so the split
# rule is the same as the built-in graders'. It never prints anything but one JSON line; the grader's own prints are
# swallowed. A crash, a timeout or a bad return value is reported for that case alone.
_HARNESS = """\
import contextlib, io, json, math, re, signal, sys, types
SRC = {src}
FUNC = {func}
LIMIT = {limit}
MAX_ANSWER = {max_answer}
MAX_ERRORS = {max_errors}
_QUESTION = re.compile({question})
{split_answers}

class _Timeout(BaseException):
    pass

def _alarm(signum, frame):
    raise _Timeout()

def _shown(v):
    s = v if isinstance(v, str) else json.dumps(v, default=str)
    return s[:200]

def _check(ret):
    if not isinstance(ret, dict):
        raise TypeError("the grader returned " + type(ret).__name__ + ", not a dict")
    if not isinstance(ret.get("passed"), bool):
        raise TypeError("the result needs `passed` as true or false")
    score = ret.get("score")
    if score is not None:
        bad = isinstance(score, bool) or not isinstance(score, (int, float))
        if bad or not math.isfinite(score) or not 0 <= score <= 1:
            raise ValueError("`score` must be a number from 0 to 1")
    note = ret.get("note")
    if note is not None and not isinstance(note, str):
        raise TypeError("`note` must be a string")
    return ret["passed"], (float(score) if score is not None else (1.0 if ret["passed"] else 0.0)), (note or "")[:200]

def main():
    real = sys.stdout
    cases = json.load(open("/grader/cases.json", encoding="utf-8"))
    try:
        answer = open("/grader/output.md", encoding="utf-8", errors="replace").read()
    except OSError:
        answer = ""
    answers = split_answers(answer, len(cases))
    passed = failed = broken = 0
    scores, errors = [], []

    def note(case, got, error=None):
        if len(errors) < MAX_ERRORS:
            entry = {{"case": case.get("case_id", case["name"]), "expected": _shown(case.get("expected")),
                     "got": _shown(got)}}
            if error:
                entry["error"] = error
            errors.append(entry)

    fn, load_error = None, None
    try:
        module = types.ModuleType("suite_grader")
        with contextlib.redirect_stdout(io.StringIO()):
            exec(compile(SRC, "grade.py", "exec"), module.__dict__)
        fn = getattr(module, FUNC)
        if not callable(fn):
            raise TypeError(FUNC + " is not callable")
    except BaseException as exc:
        load_error = "the grader file failed to load: " + type(exc).__name__ + ": " + str(exc)[:150]
    signal.signal(signal.SIGALRM, _alarm)
    for case in cases:
        text = answers.get(case["name"])
        if load_error:
            broken += 1
            note(case, None, load_error)
            continue
        if text is None:
            failed += 1
            scores.append(0.0)
            note(case, None)
            continue
        try:
            signal.setitimer(signal.ITIMER_REAL, LIMIT)
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    ret = fn(text[:MAX_ANSWER], json.loads(json.dumps(case["case"])))
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            ok, score, why = _check(ret)
        except _Timeout:
            broken += 1
            note(case, text, "the grader took longer than " + str(LIMIT) + "s")
            continue
        except Exception as exc:
            broken += 1
            note(case, text, "the grader raised " + type(exc).__name__ + ": " + str(exc)[:150])
            continue
        scores.append(score)
        if ok:
            passed += 1
        else:
            failed += 1
            note(case, why or text)
    out = {{"passed": passed, "failed": failed, "grading_errors": broken, "errors": errors,
           "score": (sum(scores) / len(scores)) if scores else None}}
    real.write("\\n" + json.dumps(out) + "\\n")
    real.flush()

main()
"""


def harness_source(source: str, function: str, timeout_s: int) -> str:
    """The container script for a `python` grader. `source` is embedded as a string and compiled in the container."""
    return _HARNESS.format(
        src=json.dumps(source),
        func=json.dumps(function),
        limit=int(timeout_s),
        max_answer=MAX_ANSWER_CHARS,
        max_errors=MAX_REPORTED_ERRORS,
        question=json.dumps(_QUESTION.pattern),
        split_answers=inspect.getsource(split_answers),
    )


# --- command graders ---


def stage_workspace(artifacts_dir: Path, dest: Path) -> list[str]:
    """Copy the agent's files into `dest` keeping their relative paths (run metadata and links are skipped)."""
    skip = {"output.md", "transcript.jsonl", "run-manifest.json"}
    names: list[str] = []
    root = artifacts_dir.resolve()
    for f in sorted(artifacts_dir.rglob("*")):
        rel = f.relative_to(artifacts_dir)
        if f.is_symlink() or not f.is_file() or rel.as_posix() in skip:
            continue
        try:
            f.resolve().relative_to(root)
        except ValueError:
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        for d in (target.parent, *target.parent.parents):
            if d == dest.parent:
                break
            os.chmod(d, 0o755)  # noqa: S103  readable by the container's non-root user; no secrets inside
        shutil.copyfile(f, target)
        os.chmod(target, 0o644)
        names.append(rel.as_posix())
    return names


def command_argv(case: dict) -> list[str]:
    """The container command: copy the read-only workspace to a scratch dir and run the suite's command there.
    The command string is data in `$1` of a fixed script, never spliced into it."""
    script = 'mkdir -p /tmp/ws && cp -R /work/. /tmp/ws/ && cd /tmp/ws && exec sh -c "$1"'
    return ["sh", "-c", script, "sh", str(case["command"])]


def command_result(cases: list[dict], returncode: int | None, stdout: str, *, timed_out: bool = False) -> dict:
    """The grading result of one `command` run: pass = exit code 0. A timeout is a fail (the agent's code hung);
    the runtime failing to start the command is a grading error, so it cannot be mistaken for the agent's fault."""
    case = cases[0]
    base = {"passed": 0, "failed": 0, "total": 1, "errors": []}
    entry = {"case": case.get("case_id", case["name"]), "expected": f"exit 0 from: {case['command']}"[:200]}
    if timed_out:
        return {**base, "failed": 1, "errors": [{**entry, "got": f"timed out after {case['timeout_s']}s"}]}
    if returncode == 0:
        return {**base, "passed": 1}
    tail = stdout.strip()[-MAX_OUTPUT_TAIL:]
    if returncode in NOT_FOUND_EXIT:
        return {**base, "total": 0, "error": f"the grading command could not run (exit {returncode}): {tail[-200:]}"}
    return {**base, "failed": 1, "errors": [{**entry, "got": f"exit {returncode}: {tail}"}]}
