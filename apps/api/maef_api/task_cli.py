"""`maef task`: scaffold, lint, preview and import bring-your-own-task suites (B.2, maef#527).

Everything here is local file work. Validation is the suite loader's (`bench.suites.load_suite`); this module only
reports its problems with file, line and a fix hint, and writes files that the loader accepts. Nothing is fetched."""

import csv
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

from .bench import suites
from .bench.families import FAMILIES
from .bench.suites import CASES_FILE, ID_PATTERN, MAX_CASES, MAX_CASES_BYTES, SUITES_DIR, TASK_FILE
from .bench.task_graders import BUILTIN_TYPES
from .experiments import splits

_ID = re.compile(ID_PATTERN)
_FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LINE = re.compile(r"^line (\d+): (.*)$", re.S)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")
IMPORT_GRADERS = ("exact", "contains", "number", "choice")


class TaskCliError(Exception):
    """A usage problem the user fixes by changing the command; the message says how."""


def tasks_root(dir_arg: str | None = None) -> Path:
    """`--dir`, else `<project>/tasks`: MAEF_HOME, else the nearest parent with maef.toml, else the current folder."""
    if dir_arg:
        return Path(dir_arg).expanduser()
    home = os.environ.get("MAEF_HOME")
    if home:
        return Path(home).expanduser().resolve() / SUITES_DIR
    cwd = Path.cwd().resolve()
    base = next((p for p in (cwd, *cwd.parents) if (p / "maef.toml").is_file()), cwd)
    return base / SUITES_DIR


def check_id(suite_id: str) -> None:
    if not _ID.fullmatch(suite_id) or len(suite_id) > 63:
        raise TaskCliError(
            f"{suite_id!r} is not a valid task id: use lowercase letters, digits and single hyphens "
            "(for example `my-quiz`), at most 63 characters"
        )
    if suite_id in FAMILIES:
        raise TaskCliError(f"{suite_id!r} is a built-in task family ({', '.join(FAMILIES)}); choose another id")


# --- lint ---

_HINTS = (
    (r"is missing$", "add the key to this line, or to task.yaml if the message names a task key"),
    (r"`expected` is empty", "give the case a non-empty `expected` answer"),
    (r"duplicate id", "give each case a unique `id`, or drop `id` to number the cases"),
    (r"not valid JSON", "each line is one complete JSON object on a single line"),
    (r"no field '", "add that field to the case, or remove the {placeholder} from the prompt"),
    (r"would show the agent the answer", "remove {expected} from the prompt: the agent must not see the answer"),
    (r"placeholder|\{", "use plain {name} placeholders; write a literal brace as {{"),
    (r"grader option", "see the grader's options in docs/TASKS.md and remove or rename the key"),
    (r"grader", "fix the `grader:` block in task.yaml; see docs/TASKS.md for each type's options"),
    (r"too large|limit|more than", "split the suite, or trim it under the size limits in docs/TASKS.md"),
    (r"must equal the folder name", "rename the folder or change `id` so they match"),
    (r"built-in task family", "rename the suite folder and its `id`"),
    (r"`expected` must be", "change `expected` to the type the grader needs (see docs/TASKS.md)"),
    (r"cases_per_run", "lower `cases_per_run` or add cases"),
    (r"not valid YAML", "check indentation and quoting in task.yaml"),
    (r"field name", "rename the key to letters, digits and underscores, not starting with a digit"),
    (r"id.*must be|tags", "fix the value type; `id` is a string or integer, `tags` a list of strings"),
)


def _hint(message: str) -> str:
    return next((h for pattern, h in _HINTS if re.search(pattern, message)), "see docs/TASKS.md")


def problem_records(suite_dir: Path, problems: list[tuple[str, str]]) -> list[dict[str, Any]]:
    out = []
    for name, message in problems:
        line = None
        m = _LINE.match(message)
        if m:
            line, message = int(m.group(1)), m.group(2)
        out.append(
            {
                "file": str(suite_dir / name) if name else str(suite_dir),
                "line": line,
                "message": message,
                "hint": _hint(message),
            }
        )
    return out


def locate(target: str, dir_arg: str | None = None) -> tuple[Path, Path | None]:
    """`(suite folder, tasks root)` for an id or a path. The root is None for a path outside the project's tasks/."""
    p = Path(target).expanduser()
    if os.sep in target or (p.is_dir() and (p / TASK_FILE).exists() and not dir_arg):
        return p, None
    if not _ID.fullmatch(target):
        raise TaskCliError(f"{target!r} is neither a valid task id nor a suite folder path")
    root = tasks_root(dir_arg)
    return root / target, root


def lint(target: str, *, dir_arg: str | None = None) -> tuple[Path, list[dict[str, Any]]]:
    directory, root = locate(target, dir_arg)
    if not directory.is_dir():
        raise TaskCliError(f"no suite folder at {directory}")
    suite, problems = suites.load_suite(directory, tasks_root=root)
    records = problem_records(directory, problems)
    for message in suites.suite_warnings(suite) if suite is not None else []:
        records.append(
            {
                "file": str(directory / TASK_FILE),
                "line": None,
                "message": message,
                "hint": "see the Graders section of docs/TASKS.md",
                "severity": "warning",
            }
        )
    return directory, records


def cmd_lint(args) -> int:
    directory, records = lint(args.target, dir_arg=args.dir)
    errors = [r for r in records if r.get("severity") != "warning"]
    if args.json:
        print(json.dumps({"suite": str(directory), "ok": not errors, "problems": records}, indent=2))
    elif not records:
        print(f"{directory}: ok")
    else:
        for r in records:
            where = f"{r['file']}:{r['line']}" if r["line"] else r["file"]
            kind = "warning: " if r.get("severity") == "warning" else ""
            print(f"{where}: {kind}{r['message']}\n    fix: {r['hint']}")
        if errors:
            print(f"{len(errors)} problem{'s' if len(errors) != 1 else ''} in {directory}", file=sys.stderr)
        else:
            print(f"{directory}: ok, with {len(records)} warning{'s' if len(records) != 1 else ''}", file=sys.stderr)
    return 1 if errors else 0


# --- new ---

_HEADER = """\
# Task suite {id}: see docs/TASKS.md for the full format.
# id: must equal this folder's name (lowercase letters, digits, hyphens).
id: {id}
# description: one or two sentences, shown to the agent at the top of the task.
description: {description}
# prompt: the question. {{field}} placeholders are filled from each case in cases.jsonl.
# {{expected}} is refused: the agent must not see the answer.
prompt: {prompt}
# answer_format (optional): how the agent should write its answer.
answer_format: {answer_format}
# cases_per_run (optional, default 1): questions answered per run. More cases per run gives a less noisy pass rate.
cases_per_run: 1
# grader: how an answer is scored, locally and deterministically. {grader_help}
grader:
{grader}
# noise (optional): up to 10 alternative prompt templates, one per noise level (level 1 is the first).
# noise:
#   - "Please answer: {{question}}"
"""

_Q = "{question}"
_SPECS: dict[str, dict[str, Any]] = {
    "exact": {
        "help": "exact: the answer equals `expected` after normalising both.",
        "prompt": _Q,
        "format": "Reply with the answer only.",
        "grader": "  type: exact\n  # normalize: any of case, whitespace, punctuation (default [whitespace])\n"
        "  normalize: [case, whitespace, punctuation]",
        "cases": [
            ("What is the capital of France?", "Paris"),
            ("What is the capital of Japan?", "Tokyo"),
            ("What is the capital of Canada?", "Ottawa"),
        ],
    },
    "contains": {
        "help": "contains: `expected` appears somewhere in the answer.",
        "prompt": _Q,
        "format": "Answer in a sentence.",
        "grader": "  type: contains\n  # ignore_case: true or false (default false)\n  ignore_case: true",
        "cases": [
            ("Which planet is known as the Red Planet?", "Mars"),
            ("Which gas do plants absorb?", "carbon dioxide"),
            ("Who wrote Hamlet?", "Shakespeare"),
        ],
    },
    "regex": {
        "help": "regex: the pattern matches the answer; {expected} becomes the escaped expected value.",
        "prompt": _Q,
        "format": "Reply with the answer only.",
        "grader": "  type: regex\n  # pattern (required); {expected} becomes the escaped expected value\n"
        "  pattern: '\\b{expected}\\b'\n  # flags: ignorecase, multiline, dotall\n  flags: [ignorecase]\n"
        "  # mode: search (default) or fullmatch\n  mode: search",
        "cases": [
            ("Name the largest ocean.", "Pacific"),
            ("Name the longest river in Africa.", "Nile"),
            ("Name the smallest continent.", "Australia"),
        ],
    },
    "number": {
        "help": "number: the answer is within tolerance of `expected`.",
        "prompt": _Q,
        "format": "Reply with the number only.",
        "grader": "  type: number\n  # abs_tol and rel_tol default to 0; the larger applies\n  abs_tol: 0.01\n"
        "  # extract: whole (default) or last_number\n  extract: last_number",
        "cases": [
            ("What is 12 times 12?", 144),
            ("What is 7 divided by 2?", 3.5),
            ("What is 2 to the power of 10?", 1024),
        ],
    },
    "choice": {
        "help": "choice: the letter A-Z the answer picks equals `expected`. No options.",
        "prompt": _Q,
        "format": "Reply with the letter of the correct option.",
        "grader": "  type: choice",
        "cases": [
            ("Which is a prime number? A) 4 B) 7 C) 9 D) 12", "B"),
            ("Which is a mammal? A) Trout B) Eagle C) Whale D) Gecko", "C"),
            ("Which is the largest? A) 0.5 B) 0.25 C) 0.75 D) 0.1", "C"),
        ],
    },
    "json_fields": {
        "help": "json_fields: every listed field of the answer's JSON equals the same field of `expected`.",
        "prompt": "Give the capital and the continent of {country} as a JSON object with keys capital and continent.",
        "format": "Reply with the JSON object only.",
        "grader": "  type: json_fields\n  # fields: names to compare (a.b is nested)\n  fields: [capital, continent]",
        "cases": [
            ("France", {"capital": "Paris", "continent": "Europe"}),
            ("Japan", {"capital": "Tokyo", "continent": "Asia"}),
            ("Kenya", {"capital": "Nairobi", "continent": "Africa"}),
        ],
    },
}


def scaffold(suite_id: str, grader: str, root: Path) -> Path:
    check_id(suite_id)
    spec = _SPECS[grader]
    directory = root / suite_id
    if directory.exists() or directory.is_symlink():
        raise TaskCliError(f"{directory} already exists; pick another id or remove it first (nothing was written)")
    text = _HEADER.format(
        id=suite_id,
        description=json.dumps(f"Describe what the agent is asked to do in {suite_id}."),
        prompt=json.dumps(spec["prompt"]),
        answer_format=json.dumps(spec["format"]),
        grader_help=spec["help"],
        grader=spec["grader"],
    )
    cases = []
    for i, (q, expected) in enumerate(spec["cases"], 1):
        row: dict[str, Any] = {"id": f"c{i:02d}"}
        row["country" if grader == "json_fields" else "question"] = q
        row["expected"] = expected
        cases.append(json.dumps(row, ensure_ascii=False))
    directory.mkdir(parents=True)
    (directory / TASK_FILE).write_text(text, encoding="utf-8")
    (directory / CASES_FILE).write_text("\n".join(cases) + "\n", encoding="utf-8")
    return directory


def cmd_new(args) -> int:
    root = tasks_root(args.dir)
    directory = scaffold(args.id, args.grader, root)
    print(f"created {directory}/{TASK_FILE} and {CASES_FILE} (grader: {args.grader})")
    print(f"next: edit them, then `maef task lint {args.id}` and `maef task preview {args.id}`")
    return 0


# --- preview ---


def cmd_preview(args) -> int:
    directory, root = locate(args.target, args.dir)
    if not directory.is_dir():
        raise TaskCliError(f"no suite folder at {directory}")
    suite, problems = suites.load_suite(directory, tasks_root=root)
    if suite is None:
        for r in problem_records(directory, problems):
            print(f"{r['file']}{':' + str(r['line']) if r['line'] else ''}: {r['message']}", file=sys.stderr)
        print("fix these first: `maef task lint` lists them with hints", file=sys.stderr)
        return 1
    if args.noise not in suite.noise_levels:
        raise TaskCliError(f"suite {suite.id} has noise levels {list(suite.noise_levels)}; got {args.noise}")
    variant = suite.sample(args.seed, args.noise)
    split = splits.split_of(suite.id, args.seed)
    print(f"suite {suite.id}: seed {args.seed}, noise level {args.noise}, split {split}")
    print("\n===== TASK TEXT (exactly what the agent receives) =====")
    print(suite.render_task(variant), end="")
    print("===== END TASK TEXT =====")
    print("\n===== EXPECTED (the agent never sees this) =====")
    for h in suite.hidden_cases(variant):
        print(f"{h['name']} (case {h['case_id']}): {json.dumps(h['expected'], ensure_ascii=False)}")
    print(f"grader: {json.dumps(suite.task.grader)}")
    return 0


# --- import ---


def _columns(value: str, what: str) -> list[str]:
    cols = [c.strip() for c in value.split(",") if c.strip()]
    if not cols:
        raise TaskCliError(f"{what} needs at least one column name")
    return cols


def read_rows(path: Path, delimiter: str) -> tuple[list[str], list[dict[str, Any]]]:
    """`(column names, rows)` of a local CSV or JSONL file, size-capped like the loader."""
    if _SCHEME.match(str(path)):
        raise TaskCliError("import reads local files only; download the file first and pass its path")
    if not path.is_file():
        raise TaskCliError(f"{path} is not a file")
    if path.stat().st_size > MAX_CASES_BYTES:
        raise TaskCliError(f"{path} is larger than the {MAX_CASES_BYTES} byte limit for a suite; split it")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise TaskCliError(f"{path} is not valid UTF-8; re-save it as UTF-8") from None
    if path.suffix.lower() in (".jsonl", ".ndjson", ".json"):
        rows: list[dict[str, Any]] = []
        for n, raw in enumerate(text.splitlines(), 1):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                raise TaskCliError(
                    f"{path}: line {n}: not valid JSON; the file must be JSONL, one object per line"
                ) from None
            if not isinstance(obj, dict):
                raise TaskCliError(f"{path}: line {n}: each line must be a JSON object")
            rows.append(obj)
        columns = list(dict.fromkeys(k for r in rows for k in r))
        return columns, rows
    if len(delimiter) != 1:
        raise TaskCliError("--delimiter must be a single character")
    reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
    columns = [c for c in (reader.fieldnames or [])]
    if not columns:
        raise TaskCliError(f"{path} has no header row")
    return columns, [dict(r) for r in reader]


def _tags(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(t) for t in value]
    return [t.strip() for t in re.split(r"[;|]", str(value or "")) if t.strip()]


def build_import(columns: list[str], rows: list[dict[str, Any]], args) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    inputs = _columns(args.input, "--input")
    for c in inputs:
        if not _FIELD.fullmatch(c):
            raise TaskCliError(
                f"column {c!r} cannot be a prompt field: names are letters, digits and underscores, not starting "
                "with a digit. Rename the column in the file (for example "
                f"{re.sub(r'[^A-Za-z0-9_]+', '_', c).strip('_') or 'field'!r})"
            )
        if c in ("expected", "id", "tags"):
            raise TaskCliError(f"column {c!r} is reserved in cases.jsonl; rename the input column")
    used = [*inputs, args.expected, *(x for x in (args.id, args.tags) if x)]
    missing = [c for c in used if c not in columns]
    if missing:
        raise TaskCliError(f"column {missing[0]!r} is not in the file (columns: {', '.join(map(repr, columns))})")
    if len(rows) > MAX_CASES:
        raise TaskCliError(f"{len(rows)} rows is more than the {MAX_CASES} case limit")
    if not rows:
        raise TaskCliError("the file has no data rows")
    cases, bad = [], []
    for i, row in enumerate(rows, 1):
        expected = row.get(args.expected)
        if expected is None or (isinstance(expected, str) and not expected.strip()):
            bad.append(f"row {i}: `{args.expected}` is empty")
            continue
        case: dict[str, Any] = {}
        if args.id:
            case["id"] = str(row.get(args.id) or "").strip() or None
        for c in inputs:
            case[c] = row.get(c) if row.get(c) is not None else ""
        case["expected"] = expected
        if args.tags:
            case["tags"] = _tags(row.get(args.tags))
        if case.get("id", "x") is None:
            bad.append(f"row {i}: `{args.id}` is empty")
            continue
        cases.append(case)
    if bad:
        raise TaskCliError("; ".join(bad[:10]) + (f" (and {len(bad) - 10} more)" if len(bad) > 10 else ""))
    prompt = f"{{{inputs[0]}}}" if len(inputs) == 1 else "\n".join(f"{c}: {{{c}}}" for c in inputs)
    task = {
        "id": args.id_,
        "description": f"Imported from {Path(args.file).name}. Edit this description to say what the agent should do.",
        "prompt": prompt,
        "answer_format": "Reply with the answer only.",
        "grader": {"type": args.grader},
    }
    return cases, task


def cmd_import(args) -> int:
    args.id_ = args.id_arg
    check_id(args.id_)
    columns, rows = read_rows(Path(args.file), args.delimiter)
    cases, task = build_import(columns, rows, args)
    body = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases)
    if len(body.encode()) > MAX_CASES_BYTES:
        raise TaskCliError(f"the cases come to more than the {MAX_CASES_BYTES} byte limit for a suite; split the file")
    directory = tasks_root(args.dir) / args.id_
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise TaskCliError(f"{directory} is not a plain folder")
    if directory.exists() and not args.force:
        raise TaskCliError(f"{directory} already exists; pass --force to overwrite its task.yaml and cases.jsonl")
    for name in (TASK_FILE, CASES_FILE):
        if (directory / name).is_symlink():
            raise TaskCliError(f"{directory / name} is a link; remove it first")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / CASES_FILE).write_text(body, encoding="utf-8")
    (directory / TASK_FILE).write_text(yaml.safe_dump(task, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(f"wrote {directory}/{TASK_FILE} and {CASES_FILE} ({len(cases)} cases)")
    _directory, records = lint(str(directory), dir_arg=None)
    for r in records:
        where = f"{r['file']}:{r['line']}" if r["line"] else r["file"]
        print(f"{where}: {r['message']}\n    fix: {r['hint']}")
    print("lint: ok" if not records else f"lint: {len(records)} problem(s)")
    return 1 if records else 0


def run(args) -> int:
    try:
        return {"new": cmd_new, "lint": cmd_lint, "preview": cmd_preview, "import": cmd_import}[args.task_cmd](args)
    except TaskCliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


GRADER_CHOICES = tuple(BUILTIN_TYPES)
