"""Task suites from files: bring your own task (maef#526).

A suite is a folder `tasks/<id>/` in the project with a `task.yaml` (prompt template, grader, options) and a
`cases.jsonl` (one JSON object per line: the input fields, `expected`, an optional `id` and `tags`). The suite is
data, graded by a built-in grader (`task_graders`) inside this process, with no container. The `python`, `command`
and `judge` graders (maef#529) add files to the folder (`grade.py`, `rubric.md`): their code is never imported or run
here. `python` and `command` run in the grading container (`code_graders`); `judge` calls a model (`judge`).

Seed -> case mapping (stable while the files are unchanged, and independent of the Python version):

* The cases are put in a fixed order by sorting them on `sha256("<suite id>:<case id>")`. This is the suite's
  "shuffle": seeds 0, 1, 2... do not walk the file top to bottom, and adding a case does not move the others'
  relative order.
* A run takes `cases_per_run` (N, default 1) consecutive cases of that order, starting at `seed * N` and wrapping
  around at the end: seed s runs cases `order[(s*N + j) % n]` for j in 0..N-1.
* `seeds: all` in an experiment spec means seeds `0 .. ceil(n/N)-1`, so every case is run once (with N > 1 and n
  not a multiple of N the last run wraps to the first cases).

`split_of("<suite id>:<seed>")` is the family-wide rule in `experiments.splits`, unchanged. `seeds: all` with a
`split:` keeps the seeds of that range which fall in the chosen splits.

The agent's answer is the run's `output.md`, i.e. the model's final reply: with one case per run the whole reply is
the answer; with N > 1 the task text asks for one `Q<k>: <answer>` line per question and each answer runs to the next
such line.
"""

import hashlib
import json
import math
import re
import string
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ..components import tree_digest
from ..project import ProjectNotFoundError, project_root
from .code_graders import (
    MAX_GRADER_BYTES,
    MAX_RUBRIC_BYTES,
    check_python_source,
    harness_source,
    read_suite_file,
)
from .families import FAMILIES
from .families.base import Variant
from .task_graders import BUILTIN_TYPES, DEFAULT_TIMEOUT_S, check_options, grade_answers

SUITES_DIR = "tasks"
TASK_FILE = "task.yaml"
CASES_FILE = "cases.jsonl"
ID_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
MAX_TASK_BYTES = 64 * 1024
MAX_CASES_BYTES = 10 * 1024 * 1024
MAX_CASES = 100_000
MAX_CASES_PER_RUN = 100
MAX_PROBLEMS = 50
OUTPUT_FILE = "output.md"
RESERVED_FIELDS = ("expected", "id", "tags")
_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ID = re.compile(ID_PATTERN)


class SuiteError(Exception):
    """A suite that cannot be used; `problems` are `(file, message)` pairs, each message naming its line if any."""

    def __init__(self, suite: str, problems: list[tuple[str, str]]):
        self.suite, self.problems = suite, problems
        shown = "; ".join(f"{f}: {m}" for f, m in problems[:3])
        more = f" (and {len(problems) - 3} more)" if len(problems) > 3 else ""
        super().__init__(f"task suite {suite} is invalid: {shown}{more}. Run `maef lint` for the full list")


# --- templates: only plain {name} fields ---


def placeholders(template: str) -> list[str]:
    """The `{name}` fields of a template, in order. Anything but a plain name (`{a.b}`, `{a[0]}`, `{a!r}`,
    `{a:>5}`, `{}`) is refused, so a template cannot reach into objects."""
    names: list[str] = []
    for _literal, name, spec, conversion in string.Formatter().parse(template):
        if name is None:
            continue
        if not _FIELD_NAME.fullmatch(name) or spec or conversion:
            raise ValueError(f"only plain {{name}} placeholders are allowed, not {{{name}}}")
        names.append(name)
    return names


def _show(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def fill(template: str, values: Mapping[str, Any]) -> str:
    out: list[str] = []
    for literal, name, _spec, _conv in string.Formatter().parse(template):
        out.append(literal)
        if name is not None:
            out.append(_show(values[name]))
    return "".join(out)


# --- the files ---


class TaskDef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=ID_PATTERN, max_length=63)
    description: str = Field(min_length=1, max_length=2000)
    prompt: str = Field(min_length=1, max_length=20000)
    instructions: str = Field(default="", max_length=20000)
    answer_format: str = Field(default="", max_length=2000)
    grader: dict
    noise: list[str] = Field(default_factory=list, max_length=10)
    metrics: list[str] = Field(default_factory=list)
    cases_per_run: int = Field(default=1, ge=1, le=MAX_CASES_PER_RUN)
    source: dict[str, Any] | None = None

    @field_validator("source")
    @classmethod
    def _source(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return value
        if any(not isinstance(k, str) or not k for k in value):
            raise ValueError("source keys must be non-empty strings")
        return value

    @field_validator("grader")
    @classmethod
    def _grader(cls, value: dict) -> dict:
        problems = check_options(value)
        if problems:
            raise ValueError("; ".join(problems))
        return value

    @model_validator(mode="after")
    def _command_one_case(self):
        if self.grader.get("type") == "command" and self.cases_per_run != 1:
            raise ValueError("a command grader runs against one run's workspace, so cases_per_run must be 1")
        return self

    @field_validator("prompt")
    @classmethod
    def _template(cls, value: str) -> str:
        placeholders(value)
        return value

    @field_validator("noise")
    @classmethod
    def _noise(cls, value: list[str]) -> list[str]:
        for t in value:
            if not t.strip():
                raise ValueError("a noise template is empty")
            placeholders(t)
        return value

    @field_validator("metrics")
    @classmethod
    def _metrics(cls, value: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", m) for m in value):
            raise ValueError("metric names are lowercase words with underscores")
        return value


@dataclass(frozen=True)
class Case:
    id: str
    fields: dict[str, Any]
    expected: Any
    tags: tuple[str, ...] = ()
    line: int = 0


def _read(path: Path, cap: int, label: str) -> tuple[bytes | None, str | None]:
    try:
        st = path.lstat()
    except OSError:
        return None, f"{label} is missing"
    if path.is_symlink() or not path.is_file():
        return None, f"{label} must be a regular file, not a link"
    if st.st_size > cap:
        return None, f"{label} is too large ({st.st_size} bytes; limit {cap})"
    try:
        return path.read_bytes(), None
    except OSError as exc:
        return None, f"{label} cannot be read: {exc.strerror}"


def parse_cases(data: bytes, *, expected_required: bool = True) -> tuple[list[Case], list[str]]:
    """The cases of a cases.jsonl and the problems (each starts `line N:`). `expected` may be left out for graders
    that do not compare with one (`command`, `judge`, `python`): it is then None."""
    cases: list[Case] = []
    problems: list[str] = []
    seen: dict[str, int] = {}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return [], ["not valid UTF-8"]
    lines = text.split("\n")
    for number, raw in enumerate(lines, 1):
        if not raw.strip():
            continue
        if len(problems) >= MAX_PROBLEMS or len(cases) > MAX_CASES:
            if len(cases) > MAX_CASES:
                problems.append(f"more than {MAX_CASES} cases")
            break
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            problems.append(f"line {number}: not valid JSON ({str(exc)[:80]})")
            continue
        if not isinstance(obj, dict):
            problems.append(f"line {number}: each line must be a JSON object")
            continue
        if "expected" not in obj and expected_required:
            problems.append(f"line {number}: `expected` is missing")
            continue
        case_id = obj.get("id", len(cases) + 1)
        if isinstance(case_id, bool) or not isinstance(case_id, (str, int)) or str(case_id) == "":
            problems.append(f"line {number}: `id` must be a non-empty string or integer")
            continue
        tags = obj.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            problems.append(f"line {number}: `tags` must be a list of strings")
            continue
        bad = [k for k in obj if k not in RESERVED_FIELDS and not _FIELD_NAME.fullmatch(k)]
        if bad:
            problems.append(f"line {number}: field name {bad[0]!r} is not a plain name (letters, digits, underscore)")
            continue
        key = str(case_id)
        if key in seen:
            problems.append(f"line {number}: duplicate id {key!r} (first on line {seen[key]})")
            continue
        seen[key] = number
        fields = {k: v for k, v in obj.items() if k not in RESERVED_FIELDS}
        cases.append(Case(key, fields, obj.get("expected"), tuple(tags), number))
    if not cases and not problems:
        problems.append("no cases: the file is empty")
    return cases, problems


def _expected_problems(task: TaskDef, cases: list[Case]) -> list[str]:
    kind, out = task.grader["type"], []
    if kind not in BUILTIN_TYPES:
        return out  # python, command and judge need no `expected`
    for c in cases:
        why = None
        empty = isinstance(c.expected, (str, list, dict)) and not (
            c.expected.strip() if isinstance(c.expected, str) else c.expected
        )
        if c.expected is None or empty:
            why = "`expected` is empty"
        elif kind == "number" and not _is_number(c.expected):
            why = "`expected` must be a number for the number grader"
        elif kind == "choice" and not (isinstance(c.expected, str) and re.fullmatch(r"[A-Za-z]", c.expected.strip())):
            why = "`expected` must be one letter A-Z for the choice grader"
        elif kind == "json_fields" and not isinstance(c.expected, dict):
            why = "`expected` must be a JSON object for the json_fields grader"
        elif kind == "json_fields" and any(f.split(".")[0] not in c.expected for f in task.grader["fields"]):
            why = "`expected` lacks a field the grader lists"
        elif kind in ("exact", "contains") and not isinstance(c.expected, (str, int, float)):
            why = "`expected` must be a string or number for this grader"
        if why:
            out.append(f"line {c.line}: {why}")
        if len(out) >= MAX_PROBLEMS:
            break
    return out


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str):
        try:
            return math.isfinite(float(value.strip().replace(",", "")))
        except ValueError:
            return False
    return False


class FileTaskSuite:
    """A `TaskFamily` over a suite's files. A built-in grader runs in this process (`grade_run`); `python` and
    `command` graders run in the grading container (`grader_source` + `hidden_cases` go to `grade.run_grader`);
    a `judge` grader calls a model (`grade_run` with a `Judge`)."""

    def __init__(
        self,
        task: TaskDef,
        cases: list[Case],
        digest: str,
        path: Path,
        grader_files: dict[str, bytes] | None = None,
    ):
        self.task, self.cases, self.digest, self.path = task, cases, digest, path
        self.grader_files = grader_files or {}
        self.kind = task.grader["type"]
        self.grades_in_process = self.kind in BUILTIN_TYPES
        self.judged = self.kind == "judge"
        self.id = task.id
        self.noise_levels = tuple(range(len(task.noise) + 1))
        self.cases_per_run = min(task.cases_per_run, len(cases))
        self._by_id = {c.id: c for c in cases}
        key = lambda c: hashlib.sha256(f"{task.id}:{c.id}".encode()).hexdigest()  # noqa: E731
        self._order = [c.id for c in sorted(cases, key=key)]

    @property
    def seed_count(self) -> int:
        """How many seeds `seeds: all` expands to: enough runs to use every case once."""
        return math.ceil(len(self.cases) / self.cases_per_run)

    def case_ids_for(self, seed: int) -> list[str]:
        n, k = len(self._order), self.cases_per_run
        return [self._order[(seed * k + j) % n] for j in range(k)]

    # --- the TaskFamily protocol ---

    def sample(self, seed: int, noise: int) -> Variant:
        if noise not in self.noise_levels:
            raise ValueError(f"suite {self.id} has noise levels {list(self.noise_levels)}; got {noise}")
        return Variant(family=self.id, seed=seed, noise=noise, params={"cases": self.case_ids_for(seed)})

    def _cases(self, v: Variant) -> list[Case]:
        return [self._by_id[i] for i in v.params["cases"]]

    def render_task(self, v: Variant) -> str:
        t = self.task
        template = t.prompt if v.noise == 0 else t.noise[v.noise - 1]
        cases = self._cases(v)
        parts = [f"# Task: {t.id}\n", t.description.strip() + "\n"]
        if t.instructions.strip():
            parts.append(t.instructions.strip() + "\n")
        if len(cases) == 1:
            parts.append(fill(template, cases[0].fields).strip() + "\n")
            parts.append("Your final reply is graded as the answer, so reply with the answer itself.")
        else:
            parts.append(
                f"Answer all {len(cases)} questions. Reply with one line per question, written `Q1: <answer>`, "
                "`Q2: <answer>` and so on; your final reply is graded."
            )
            parts += [f"## Q{i}\n\n{fill(template, c.fields).strip()}\n" for i, c in enumerate(cases, 1)]
        if t.answer_format.strip():
            parts.append(f"Answer format: {t.answer_format.strip()}")
        return "\n".join(parts).rstrip() + "\n"

    def hidden_cases(self, v: Variant) -> list[dict]:
        g, out = self.task.grader, []
        for i, c in enumerate(self._cases(v), 1):
            row: dict = {"name": f"Q{i}", "case_id": c.id, "expected": c.expected, "grader": g}
            if self.kind in ("python", "judge"):
                row["case"] = {**c.fields, "id": c.id, "expected": c.expected, "tags": list(c.tags)}
            if self.kind == "python":
                row.update(kind="python", timeout_s=g.get("timeout_s", DEFAULT_TIMEOUT_S))
            if self.kind == "command":
                row.update(kind="command", command=g["run"], timeout_s=g["timeout_s"])
            out.append(row)
        return out

    def grader_source(self, v: Variant) -> str:
        """The script the grading container runs. A `python` grader: the harness with the suite's grade file
        embedded (compiled in the container, never here). Every other kind has none: built-in and judge graders run
        in `grade_run`, a command grader is run by `grade.run_grader` from the case. The stub prints no result, so a
        mistaken container grading reports an error rather than a pass."""
        if self.kind == "python":
            g = self.task.grader
            source = self.grader_files[g["file"]].decode("utf-8")
            return harness_source(source, g.get("function", "grade"), g.get("timeout_s", DEFAULT_TIMEOUT_S))
        return "# this suite is not graded by a container script\n"

    # --- grading ---

    def grade_run(self, v: Variant, directory: Path, judge=None) -> dict:
        """Grade a run from its downloaded artifacts (`output.md`, the final reply). The built-in graders are pure
        functions over the text, in this process. `judge` (a `judge.Judge`) is needed for, and used only by, a judge
        grader. A python or command grader is never graded here: asking is an error, not an in-process run."""
        if self.kind in ("python", "command"):
            raise RuntimeError(f"a {self.kind} grader runs in the grading container, not in this process")
        out = directory / OUTPUT_FILE
        text = out.read_text(encoding="utf-8", errors="replace") if out.is_file() and not out.is_symlink() else ""
        if self.judged:
            if judge is None:
                return {"passed": 0, "failed": 0, "total": 0, "errors": [], "error": "no judge model is available"}
            return judge.grade(text, self.hidden_cases(v))
        return grade_answers(text, self.hidden_cases(v))

    @property
    def grader_image(self) -> str | None:
        """The `image` a `python` or `command` grader runs in; None for the default (the python-sandbox image)."""
        return self.task.grader.get("image")

    @property
    def judge_spec(self) -> dict | None:
        """`{profile, rubric (text), repeats}` of a judge grader, else None."""
        if not self.judged:
            return None
        g = self.task.grader
        return {
            "profile": g["profile"],
            "rubric": self.grader_files[g["rubric"]].decode("utf-8", errors="replace"),
            "repeats": g.get("repeats", 1),
        }


# --- loading ---


def load_suite(
    directory: Path | str, *, tasks_root: Path | None = None
) -> tuple[FileTaskSuite | None, list[tuple[str, str]]]:
    """Read and check one suite folder: `(suite, problems)`. The suite is None when it cannot be used; `problems` is
    every `(file, message)` found, so one pass shows the whole fix list. No code from the files is run."""
    directory = Path(directory)
    problems: list[tuple[str, str]] = []
    if directory.is_symlink() or (tasks_root is not None and tasks_root.is_symlink()):
        return None, [("", "the suite folder must not be a link")]
    if tasks_root is not None and directory.resolve().parent != tasks_root.resolve():
        return None, [("", "the suite folder is outside tasks/")]
    task_bytes, why = _read(directory / TASK_FILE, MAX_TASK_BYTES, TASK_FILE)
    cases_bytes, why_cases = _read(directory / CASES_FILE, MAX_CASES_BYTES, CASES_FILE)
    if why:
        problems.append((TASK_FILE, why))
    if why_cases:
        problems.append((CASES_FILE, why_cases))
    task = None
    if task_bytes is not None:
        try:
            data = yaml.safe_load(task_bytes.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("task.yaml must be a mapping")
            task = TaskDef.model_validate(data)
        except (yaml.YAMLError, UnicodeDecodeError):
            problems.append((TASK_FILE, "not valid YAML"))
        except ValidationError as exc:
            for e in exc.errors():
                where = ".".join(str(p) for p in e["loc"])
                msg = str(e["msg"]).removeprefix("Value error, ")
                problems.append((TASK_FILE, f"{where}: {msg}" if where else msg))
        except ValueError as exc:
            problems.append((TASK_FILE, str(exc)))
    cases: list[Case] = []
    if cases_bytes is not None:
        needs_expected = task is None or task.grader.get("type") in BUILTIN_TYPES
        cases, case_problems = parse_cases(cases_bytes, expected_required=needs_expected)
        problems += [(CASES_FILE, p) for p in case_problems]
    grader_files: dict[str, bytes] = {}
    if task is not None:
        grader_files, file_problems = _grader_files(directory, task.grader)
        problems += file_problems
    if task is not None:
        if task.id != directory.name:
            problems.append((TASK_FILE, f"id {task.id!r} must equal the folder name {directory.name!r}"))
        if task.id in FAMILIES:
            problems.append((TASK_FILE, f"id {task.id!r} is a built-in task family; rename the suite"))
        if cases:
            problems += [(CASES_FILE, p) for p in _expected_problems(task, cases)]
            problems += _template_problems(task, cases)
            if task.cases_per_run > len(cases):
                problems.append((TASK_FILE, f"cases_per_run {task.cases_per_run} is more than the {len(cases)} cases"))
    if problems or task is None or task_bytes is None or cases_bytes is None:
        return None, problems[:MAX_PROBLEMS]
    digest = tree_digest({TASK_FILE: task_bytes, CASES_FILE: cases_bytes, **grader_files})
    return FileTaskSuite(task, cases, digest, directory, grader_files), []


def _grader_files(directory: Path, grader: dict) -> tuple[dict[str, bytes], list[tuple[str, str]]]:
    """The files a `python` or `judge` grader names, read from the suite folder (escapes, links, size and, for
    Python, the function's presence checked without running anything), plus the judge's profile check. The files
    are part of the suite's digest, so a changed grader is a changed suite."""
    kind = grader.get("type")
    problems: list[tuple[str, str]] = []
    files: dict[str, bytes] = {}
    if kind == "python":
        name = grader["file"]
        data, why = read_suite_file(directory, name, MAX_GRADER_BYTES, "grader.file")
        if why:
            problems.append((TASK_FILE, why))
        elif data is not None:
            files[name] = data
            problems += [(name, p) for p in check_python_source(data, grader.get("function", "grade"), name)]
    elif kind == "judge":
        name = grader["rubric"]
        data, why = read_suite_file(directory, name, MAX_RUBRIC_BYTES, "grader.rubric")
        if why:
            problems.append((TASK_FILE, why))
        elif data is not None:
            files[name] = data
            if not data.strip():
                problems.append((name, "the rubric is empty"))
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                problems.append((name, "the rubric is not valid UTF-8"))
        if profile_bytes(directory, grader["profile"]) is None:
            problems.append((TASK_FILE, f"grader.profile: no model profile {grader['profile']!r} in model-profiles/"))
    return files, problems


def profile_bytes(directory: Path, profile_id: str) -> bytes | None:
    """The YAML bytes of the project's model profile, or None. The project is the folder above `tasks/`."""
    from ..registry import ModelProfileRegistry

    registry = ModelProfileRegistry(directory.resolve().parent.parent / "model-profiles")
    try:
        if registry.get_profile(profile_id) is None:
            return None
        return (registry.root / f"{profile_id}.yaml").read_bytes()
    except Exception:  # noqa: BLE001  # an unreadable or invalid profile is "no usable profile" for this check
        return None


def _template_problems(task: TaskDef, cases: list[Case]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for label, template in [("prompt", task.prompt), *[(f"noise.{i}", t) for i, t in enumerate(task.noise)]]:
        names = set(placeholders(template))
        if "expected" in names:
            out.append((TASK_FILE, f"{label}: {{expected}} would show the agent the answer"))
        for name in sorted(names - {"expected"}):
            missing = next((c for c in cases if name not in c.fields), None)
            if missing is not None:
                out.append((CASES_FILE, f"line {missing.line}: no field {name!r} for the {{{name}}} in {label}"))
    return out


# --- discovery ---

_CACHE: dict[tuple, FileTaskSuite] = {}


def _root(root: Path | str | None) -> Path | None:
    if root is not None:
        return Path(root)
    try:
        return project_root()
    except ProjectNotFoundError:
        return None


def suite_ids(root: Path | str | None = None) -> list[str]:
    base = _root(root)
    directory = base / SUITES_DIR if base is not None else None
    if directory is None or not directory.is_dir() or directory.is_symlink():
        return []
    return sorted(
        p.name for p in directory.iterdir() if p.is_dir() and (p / TASK_FILE).exists() and _ID.fullmatch(p.name)
    )


def clashes(family_id: str, root: Path | str | None = None) -> bool:
    """True when the project has a suite folder named like a built-in family."""
    base = _root(root)
    return family_id in FAMILIES and base is not None and (base / SUITES_DIR / family_id).is_dir()


def known_family_ids(root: Path | str | None = None) -> list[str]:
    return [*FAMILIES, *[i for i in suite_ids(root) if i not in FAMILIES]]


def project_suite(family_id: str, root: Path | str | None = None) -> FileTaskSuite | None:
    """The project's suite with this id, None when there is none; SuiteError when it exists but is invalid."""
    base = _root(root)
    if base is None or not _ID.fullmatch(family_id):  # the id becomes a folder name: only plain names get here
        return None
    directory = base / SUITES_DIR / family_id
    if not (directory / TASK_FILE).exists():
        return None
    stamp = []  # every file of the folder, so an edit to grade.py or rubric.md is seen
    for path in sorted(directory.rglob("*")):
        try:
            st = path.lstat()
            stamp.append((str(path), st.st_mtime_ns, st.st_size))
        except OSError:
            stamp.append(None)
    key = (str(directory.resolve()), tuple(stamp))
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    suite, problems = load_suite(directory, tasks_root=base / SUITES_DIR)
    if suite is None:
        raise SuiteError(family_id, problems)
    if len(_CACHE) > 16:
        _CACHE.clear()
    _CACHE[key] = suite
    return suite


def resolve_family(family_id: str, root: Path | str | None = None):
    """The built-in family or the project's suite; None if neither. The built-in wins an id clash (and lint and
    spec validation refuse the clash). Raises SuiteError for a broken suite."""
    if family_id in FAMILIES:
        return FAMILIES[family_id]
    return project_suite(family_id, root)


def require_family(family_id: str, root: Path | str | None = None):
    """Like `resolve_family` but a missing family is a KeyError (a spec that validated names one that exists)."""
    family = resolve_family(family_id, root)
    if family is None:
        raise KeyError(family_id)
    return family


def suite_ref(family_id: str, root: Path | str | None = None) -> dict | None:
    """What a run pins about its task suite (id, content digest, size); None for a built-in family."""
    try:
        suite = project_suite(family_id, root) if family_id not in FAMILIES else None
    except SuiteError:
        return None
    if suite is None:
        return None
    ref: dict = {
        "id": suite.id,
        "digest": suite.digest,
        "cases": len(suite.cases),
        "cases_per_run": suite.cases_per_run,
    }
    if suite.grader_image:  # the grading image is pinned, so a changed image is a changed manifest
        ref["grader_image"] = suite.grader_image
    spec = suite.judge_spec
    if spec is not None:  # the judge model profile and the rubric are pinned, so a changed judge is a changed manifest
        raw = profile_bytes(suite.path, spec["profile"])
        ref["judge"] = {
            "profile_id": spec["profile"],
            "profile_digest": hashlib.sha256(raw).hexdigest() if raw is not None else None,
            "rubric_digest": "sha256:" + hashlib.sha256(spec["rubric"].encode()).hexdigest(),
            "repeats": spec["repeats"],
        }
    return ref


def suite_warnings(suite: FileTaskSuite) -> list[str]:
    """Things worth knowing that do not make a suite unusable."""
    if not suite.judged:
        return []
    repeats = suite.judge_spec["repeats"]  # ty: ignore[not-subscriptable]
    return [
        "a judge grader costs money (one model call per case answered"
        + (f", times {repeats} repeats" if repeats > 1 else "")
        + ") and is noisy: the same answer can be judged differently. Set `repeats` above 1 to measure the noise, "
        "and prefer a code grader where the answer can be checked exactly"
    ]


@dataclass
class SuiteReport:
    name: str
    problems: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def check_project(root: Path | str) -> list[SuiteReport]:
    """Every folder under tasks/ checked: for `maef lint`."""
    base = Path(root) / SUITES_DIR
    if not base.is_dir():
        return []
    reports: list[SuiteReport] = []
    if base.is_symlink():
        return [SuiteReport("", [("", "tasks/ must not be a link")])]
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() and not entry.is_symlink():
            continue
        report = SuiteReport(entry.name)
        if not _ID.fullmatch(entry.name):
            report.problems.append(("", "the folder name must be lowercase letters, digits and hyphens"))
        elif clashes(entry.name, root):
            report.problems.append(("", f"{entry.name!r} is the id of a built-in task family; rename the folder"))
        else:
            suite, report.problems = load_suite(entry, tasks_root=base)
            report.warnings = suite_warnings(suite) if suite is not None else []
        reports.append(report)
    return reports
