"""Built-in graders for task suites from files (`tasks/<id>/task.yaml`). Pure functions: no network, no container,
no user code. A grader compares one answer text with one case's `expected` value.

Every grader here is deterministic and bounded: answers are cut to `MAX_ANSWER_CHARS` before any pattern runs and
`regex` patterns are length-capped and checked for nested quantifiers (the usual cause of catastrophic backtracking),
so a hostile `task.yaml` or a hostile answer cannot hang the grading process.
"""

import json
import math
import os
import re
import string
from collections.abc import Mapping
from typing import Any

from ..models import is_pinned_image
from ..sandbox import ALLOW_UNPINNED_ENV

BUILTIN_TYPES = ("exact", "contains", "regex", "number", "choice", "json_fields")
# python (a grade function), command (a shell command over the agent's workspace) and judge (a model) are not pure
# functions: python and command run in a container, judge calls a model. See `code_graders` and `judge`.
CODE_TYPES = ("python", "command", "judge")
GRADER_TYPES = (*BUILTIN_TYPES, *CODE_TYPES)
DEFAULT_TIMEOUT_S = 10
MAX_TIMEOUT_S = 600
MAX_REPEATS = 9
NORMALISATIONS = ("case", "whitespace", "punctuation")
MAX_ANSWER_CHARS = 20_000
MAX_PATTERN_CHARS = 200
MAX_REPORTED_ERRORS = 20
_SHOWN = 200  # characters of an expected/got value kept in an error entry

_NUMBER = re.compile(r"[-+]?(?:\d[\d,]*\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_FENCE = re.compile(r"```[A-Za-z0-9_-]*[ \t]*\n(.*?)```", re.DOTALL)
_QUESTION = re.compile(r"^[ \t]*Q(\d+)[ \t]*[:.)=-][ \t]?(.*)$")
_NESTED_QUANTIFIER = re.compile(r"[+*}]\)?\s*[+*{]|\([^()]*[+*}][^()]*\)[+*{]")
_FLAGS = {"ignorecase": re.IGNORECASE, "multiline": re.MULTILINE, "dotall": re.DOTALL}


class GraderOptionError(ValueError):
    """A grader declaration that cannot be used (reported by lint with the problem, never at grading time)."""


def check_options(grader: dict) -> list[str]:
    """Problems with a `grader:` mapping from task.yaml (empty when usable)."""
    if not isinstance(grader, dict):
        return ["grader must be a mapping with a `type`"]
    kind = grader.get("type")
    if kind not in GRADER_TYPES:
        return [f"grader.type must be one of {', '.join(GRADER_TYPES)}; got {kind!r}"]
    allowed = {
        "exact": {"normalize"},
        "contains": {"ignore_case"},
        "regex": {"pattern", "flags", "mode"},
        "number": {"abs_tol", "rel_tol", "extract"},
        "choice": set(),
        "json_fields": {"fields"},
        "python": {"file", "function", "timeout_s", "image"},
        "command": {"run", "timeout_s", "image"},
        "judge": {"profile", "rubric", "repeats"},
    }[kind]
    problems = [
        f"grader option {k!r} is not valid for type {kind} (valid: {sorted(allowed) or 'none'})"
        for k in sorted(grader)
        if k not in allowed | {"type"}
    ]
    if kind == "exact" and "normalize" in grader:
        norm = grader["normalize"]
        if not isinstance(norm, list) or any(n not in NORMALISATIONS for n in norm):
            problems.append(f"grader.normalize must be a list drawn from {', '.join(NORMALISATIONS)}")
    if kind == "contains" and not isinstance(grader.get("ignore_case", False), bool):
        problems.append("grader.ignore_case must be true or false")
    if kind == "regex":
        problems += _regex_problems(grader)
    if kind == "number":
        for key in ("abs_tol", "rel_tol"):
            v = grader.get(key, 0)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 or not math.isfinite(v):
                problems.append(f"grader.{key} must be a number >= 0")
        if grader.get("extract", "whole") not in ("whole", "last_number"):
            problems.append("grader.extract must be `whole` or `last_number`")
    if kind == "json_fields":
        fields = grader.get("fields")
        if not isinstance(fields, list) or not fields or not all(isinstance(f, str) and f for f in fields):
            problems.append("grader.fields must be a non-empty list of field names")
    if kind in CODE_TYPES:
        problems += _code_problems(kind, grader)
    return problems


def _code_problems(kind: str, g: dict) -> list[str]:
    out: list[str] = []

    def text(key: str, required: bool = True) -> None:
        v = g.get(key)
        if v is None and not required:
            return
        if not isinstance(v, str) or not v.strip():
            out.append(f"grader.{key} is required for type {kind} (a non-empty string)")
        elif len(v) > 500:
            out.append(f"grader.{key} is too long ({len(v)} characters; at most 500)")

    if kind == "python":
        text("file")
        if not isinstance(g.get("function", "grade"), str) or not str(g.get("function", "grade")).isidentifier():
            out.append("grader.function must be a Python function name")
    elif kind == "command":
        text("run")
    else:
        text("profile")
        text("rubric")
        r = g.get("repeats", 1)
        if isinstance(r, bool) or not isinstance(r, int) or not 1 <= r <= MAX_REPEATS:
            out.append(f"grader.repeats must be a whole number from 1 to {MAX_REPEATS}")
    if kind in ("python", "command") and "image" in g:
        out += image_problems(g["image"])
    if kind in ("python", "command"):
        t = g.get("timeout_s", DEFAULT_TIMEOUT_S if kind == "python" else None)
        if kind == "command" and t is None:
            out.append("grader.timeout_s is required for type command (seconds)")
        elif isinstance(t, bool) or not isinstance(t, int) or not 1 <= t <= MAX_TIMEOUT_S:
            out.append(f"grader.timeout_s must be a whole number of seconds from 1 to {MAX_TIMEOUT_S}")
    return out


def image_problems(image: Any, env: Mapping[str, str] | None = None) -> list[str]:
    """Problems with a grader's `image`: it must be pinned by digest, like a sandbox profile image, unless the
    environment allows tags (`MAEF_ALLOW_UNPINNED_IMAGES=1`)."""
    env = os.environ if env is None else env
    if not isinstance(image, str) or not image.strip() or len(image) > 300:
        return ["grader.image must be an image reference (a non-empty string)"]
    if not is_pinned_image(image) and env.get(ALLOW_UNPINNED_ENV) != "1":
        return [
            f"grader.image {image!r} is not pinned by digest. Fix: use `name@sha256:<64 hex>` "
            f"(`docker inspect --format '{{{{index .RepoDigests 0}}}}' IMAGE` after pushing it), "
            f"or set {ALLOW_UNPINNED_ENV}=1 for a local image"
        ]
    return []


def _regex_problems(grader: dict) -> list[str]:
    pattern = grader.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return ["grader.pattern is required for type regex"]
    problems: list[str] = []
    if len(pattern) > MAX_PATTERN_CHARS:
        problems.append(f"grader.pattern is longer than {MAX_PATTERN_CHARS} characters")
    if _NESTED_QUANTIFIER.search(pattern):
        problems.append("grader.pattern has a repeated group inside a repeat, which can backtrack without end")
    flags = grader.get("flags", [])
    if not isinstance(flags, list) or any(f not in _FLAGS for f in flags):
        problems.append(f"grader.flags must be a list drawn from {', '.join(_FLAGS)}")
    if grader.get("mode", "search") not in ("search", "fullmatch"):
        problems.append("grader.mode must be `search` or `fullmatch`")
    try:
        re.compile(pattern.replace("{expected}", "x"))
    except re.error as exc:
        problems.append(f"grader.pattern is not a valid regular expression: {exc}")
    return problems


# --- helpers ---


def normalise_text(text: str, how: list[str] | None = None) -> str:
    """`exact` normalisation. Whitespace (trim, collapse runs) is the default; `case` lowercases; `punctuation`
    removes ASCII punctuation (applied before whitespace so `a - b` and `a b` can agree)."""
    how = ["whitespace"] if how is None else how
    out = str(text)
    if "case" in how:
        out = out.casefold()
    if "punctuation" in how:
        out = out.translate(str.maketrans("", "", string.punctuation))
    if "whitespace" in how or "punctuation" in how:
        out = " ".join(out.split())
    return out


def _shown(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _SHOWN:
        return value[:_SHOWN] + "..."
    return value


def last_number(text: str) -> float | None:
    found = _NUMBER.findall(text)
    for raw in reversed(found):
        try:
            return float(raw.replace(",", ""))
        except ValueError:
            continue
    return None


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", ""))
        except ValueError:
            return None
    return None


def extract_choice(text: str) -> str | None:
    """The letter A-Z an answer picks: the whole answer when it is one letter, else the last `answer is X` /
    `Answer: X`, else the last line that starts with `X)` or `X.`. None when nothing matches."""
    body = text.strip()
    m = re.fullmatch(r"\(?([A-Za-z])\)?[.):]?", body)
    if m:
        return m.group(1).upper()
    found = re.findall(r"\banswer\s*(?:is|=|:)?\s*\(?([A-Za-z])\b", body, flags=re.IGNORECASE)
    if found:
        return found[-1].upper()
    for line in reversed(body.splitlines()):
        m = re.match(r"^\s*\(?([A-Z])[).:]", line)
        if m:
            return m.group(1)
    return None


def parse_json_answer(text: str) -> Any:
    """Parse an answer as JSON, tolerating a ```json fence or prose around one object. Raises ValueError."""
    body = text.strip()
    candidates = [body]
    fence = _FENCE.search(body)
    if fence:
        candidates.insert(0, fence.group(1).strip())
    if "{" in body and "}" in body:
        candidates.append(body[body.index("{") : body.rindex("}") + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    raise ValueError("the answer is not JSON")


def _field(data: Any, path: str) -> Any:
    for part in path.split("."):
        if isinstance(data, dict) and part in data:
            data = data[part]
        elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            raise KeyError(path)
    return data


# --- the graders: (answer text, expected, grader options) -> (passed, got) ---


def _exact(text, expected, g):
    how = g.get("normalize")
    return normalise_text(text, how) == normalise_text(str(expected), how), text


def _contains(text, expected, g):
    hay, needle = (text.casefold(), str(expected).casefold()) if g.get("ignore_case") else (text, str(expected))
    return needle in hay, text


def _regex(text, expected, g):
    flags = 0
    for f in g.get("flags", []):
        flags |= _FLAGS[f]
    pattern = g["pattern"].replace("{expected}", re.escape(str(expected)))
    compiled = re.compile(pattern, flags)
    hit = compiled.fullmatch(text.strip()) if g.get("mode", "search") == "fullmatch" else compiled.search(text)
    return hit is not None, text


def _number(text, expected, g):
    want = _to_float(expected)
    got = last_number(text) if g.get("extract", "whole") == "last_number" else _to_float(text)
    if want is None or got is None:
        return False, got if got is not None else text
    tol = max(float(g.get("abs_tol", 0)), float(g.get("rel_tol", 0)) * abs(want))
    return abs(got - want) <= tol, got


def _choice(text, expected, g):
    got = extract_choice(text)
    return got is not None and got == str(expected).strip().upper(), got


def _json_fields(text, expected, g):
    try:
        data = parse_json_answer(text)
    except ValueError:
        return False, text
    if not isinstance(expected, dict):
        return False, "expected must be a JSON object"
    wrong: dict[str, Any] = {}
    for name in g["fields"]:
        try:
            want = _field(expected, name)
        except KeyError:
            return False, f"expected has no field {name}"
        try:
            got = _field(data, name)
        except KeyError:
            wrong[name] = None
            continue
        if got != want or isinstance(got, bool) != isinstance(want, bool):
            wrong[name] = got
    return not wrong, wrong or data


_GRADERS = {
    "exact": _exact,
    "contains": _contains,
    "regex": _regex,
    "number": _number,
    "choice": _choice,
    "json_fields": _json_fields,
}


def grade_one(text: str, expected: Any, grader: dict) -> tuple[bool, Any]:
    """(passed, what the grader saw). Never raises: an unusable answer or declaration is a fail."""
    try:
        return _GRADERS[grader["type"]](str(text)[:MAX_ANSWER_CHARS], expected, grader)
    except Exception:  # noqa: BLE001  # the contract is to report a failed case, not raise
        return False, None


def split_answers(text: str, count: int) -> dict[str, str]:
    """`Q1`..`Qn` -> answer text. With one question the whole text is the answer. With several, an answer starts at
    a line like `Q3: ...` and runs to the next such line; a question with no line has no answer."""
    if count <= 1:
        return {"Q1": str(text)}
    answers: dict[str, list[str]] = {}
    current: str | None = None
    for line in str(text).splitlines():
        m = _QUESTION.match(line)
        if m:
            current = f"Q{int(m.group(1))}"
            answers[current] = [m.group(2)]
        elif current is not None:
            answers[current].append(line)
    return {k: "\n".join(v).strip() for k, v in answers.items()}


def grade_answers(text: str, cases: list[dict]) -> dict:
    """Score an answer text against hidden cases: each `{"name": "Q1", "expected": ..., "grader": {...}}`.
    -> {"passed", "failed", "total", "errors": [{case, expected, got}]} like the container graders."""
    given = split_answers(text, len(cases))
    errors, passed = [], 0
    for case in cases:
        got_text = given.get(case["name"])
        ok, got = (False, None) if got_text is None else grade_one(got_text, case["expected"], case["grader"])
        if ok:
            passed += 1
        elif len(errors) < MAX_REPORTED_ERRORS:
            errors.append(
                {"case": case.get("case_id", case["name"]), "expected": _shown(case["expected"]), "got": _shown(got)}
            )
    return {"passed": passed, "failed": len(cases) - passed, "total": len(cases), "errors": errors}
