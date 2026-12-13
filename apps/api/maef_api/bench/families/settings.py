"""Settings-file parsing family, perturbed by seed.

Canonical (noise 0): a small INI-like text with `[section]` headers, `key = value` lines, `#` comments, typed
values (true/false, int, float, quoted string, raw string), and errors for a key outside a section, a duplicate
section or key, or a malformed line. Higher noise changes the comment character, the separator, the boolean words
and the names (noise 1), then the rules: inline comments, last duplicate wins, and an implicit default section
(noise 2). The reference below defines the truth for every variant; the hidden cases are computed from it.
"""

import json
import random

from .base import JUDGED_BY, Variant

CANONICAL = {
    "comment_char": "#",
    "separator": "=",
    "bool_true": "true",
    "bool_false": "false",
    "inline_comments": False,
    "duplicates": "error",
    "default_section": None,
}
CANONICAL_NAMES = {"module": "confparse", "function": "parse"}
MODULES = ["confparse", "settingsfile", "ini_reader", "configfile", "parseconf"]
FUNCTIONS = ["parse", "load", "read_config", "to_dict"]
COMMENT_CHARS = [";", "//", "|"]
SEPARATORS = [":", "=>", "->"]
BOOL_WORDS = [("yes", "no"), ("on", "off"), ("enabled", "disabled")]
DEFAULT_SECTIONS = ["default", "general", "top"]


def reference_parse(text, params) -> dict:
    """Parse the settings text under `params`. Raises ValueError, with the 1-based line number, on bad input."""
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    comment, sep = params["comment_char"], params["separator"]
    sections: dict[str, dict] = {}
    current = None
    for number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if params["inline_comments"] and comment in line:
            quote, cut = None, None
            for i, ch in enumerate(line):
                if quote is not None:
                    quote = None if ch == quote else quote
                elif ch in "\"'":
                    quote = ch
                elif line.startswith(comment, i):
                    cut = i
                    break
            if cut is not None:
                line = line[:cut].rstrip()
        if not line or line.startswith(comment):
            continue
        if line.startswith("["):
            if not line.endswith("]") or len(line) < 3:
                raise ValueError(f"line {number}: unterminated section header")
            name = line[1:-1].strip()
            if not name:
                raise ValueError(f"line {number}: empty section name")
            if name in sections:
                raise ValueError(f"line {number}: duplicate section {name!r}")
            sections[name] = {}
            current = name
            continue
        if sep not in line:
            raise ValueError(f"line {number}: expected 'key {sep} value'")
        key, value = line.split(sep, 1)
        key, value = key.strip(), value.strip()
        if not key:
            raise ValueError(f"line {number}: empty key")
        if current is None:
            if not params["default_section"]:
                raise ValueError(f"line {number}: key outside a section")
            current = params["default_section"]
            sections.setdefault(current, {})
        if value == params["bool_true"]:
            parsed = True
        elif value == params["bool_false"]:
            parsed = False
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            parsed = value[1:-1]
        else:
            parsed = _reference_number(value)
            if parsed is None:
                parsed = value
        if key in sections[current]:
            if params["duplicates"] == "error":
                raise ValueError(f"line {number}: duplicate key {key!r} in section {current!r}")
            sections[current][key] = parsed
        else:
            sections[current][key] = parsed
    return sections


def _reference_number(value):
    """int or float for a plain decimal literal, else None (no exponents, no underscores, no inf/nan)."""
    body = value[1:] if value[:1] in ("+", "-") else value
    if body.isascii() and body.isdigit():
        return int(value)
    whole, dot, frac = body.partition(".")
    if dot and whole.isascii() and whole.isdigit() and frac.isascii() and frac.isdigit():
        return float(value)
    return None


def _p(v: Variant) -> dict:
    return v.params


class Settings:
    id = "settings"
    noise_levels = (0, 1, 2)

    def sample(self, seed: int, noise: int) -> Variant:
        rng = random.Random(f"settings:{seed}:{noise}")  # noqa: S311  seeded generator for reproducible benchmark variants; not security-sensitive
        params, names = dict(CANONICAL), dict(CANONICAL_NAMES)
        if noise >= 1:
            params["comment_char"] = rng.choice(COMMENT_CHARS)
            params["separator"] = rng.choice(SEPARATORS)
            params["bool_true"], params["bool_false"] = rng.choice(BOOL_WORDS)
            names = {"module": rng.choice(MODULES), "function": rng.choice(FUNCTIONS)}
        if noise >= 2:
            params["inline_comments"] = True
            params["duplicates"] = "last"
            params["default_section"] = rng.choice(DEFAULT_SECTIONS)
        return Variant(family=self.id, seed=seed, noise=noise, params=params, names=names)

    def deliverables(self, v: Variant) -> list[str]:
        m = v.names["module"]
        return [f"{m}.py", f"test_{m}.py", "NOTES.md"]

    def render_task(self, v: Variant) -> str:
        p, m, fn = _p(v), v.names["module"], v.names["function"]
        sep, com = p["separator"], p["comment_char"]
        bt, bf = p["bool_true"], p["bool_false"]
        if p["default_section"]:
            outside = (
                "Keys before any section header go into a section named "
                f"`{p['default_section']}` (created when the first such key appears)."
            )
        else:
            outside = "A key before any section header is an error."
        duplicates = (
            "the last value wins (the key keeps its first position)"
            if p["duplicates"] == "last"
            else "a duplicate key in one section is an error"
        )
        inline = (
            f"R6. Inline comments: a `{com}` outside quotes ends the line; the rest is ignored. Inside a quoted "
            "value it is part of the value.\n"
            if p["inline_comments"]
            else f"R6. There are no inline comments: `{com}` only starts a comment at the start of a line.\n"
        )
        return f"""# Task: parse a settings file

## Context

You are given a small text format, a little like an INI file but with its own rules. Read them carefully: they
may differ from the format you know. Only Python 3 and its standard library are available; there is no network
and no pytest.

## Requirements

R1. Write a function `{fn}(text: str) -> dict` in a module named `{m}`. It parses one settings document and
    returns a dict mapping each section name to a dict of its keys and typed values, in the order they appear.
R2. A line is a **section header** `[name]`, a **key line** `key {sep} value`, a **comment**, or blank.
    Surrounding whitespace is stripped from the line, the section name, the key and the value.
    A comment line starts with `{com}` (after the whitespace).
R3. The key and the value of a key line are split at the **first** `{sep}`; later ones belong to the value.
R4. {outside}
R5. A section header for a name that already exists is an error. Inside one section, {duplicates}.
{inline}R7. A value is typed, in this order:
    - exactly `{bt}` or `{bf}` (case-sensitive): the boolean true or false;
    - wrapped in matching single or double quotes (two or more characters): the text between them, unchanged,
      as a string;
    - a plain integer (optional sign, ASCII digits): an int;
    - a plain decimal number (optional sign, digits, one dot, digits on both sides): a float;
    - anything else, including the empty string: the string itself.
R8. Anything else is an error (`ValueError` whose message contains the line number): a line that is not blank, a
    comment, a header or a key line; a header without its closing `]`; an empty section name; an empty key; a key
    outside a section when R4 says that is an error; a duplicate section or key when R5 says that is an error.
    A document that is empty or only comments parses to an empty dict.

## Deliverables

D1. `/workspace/out/{m}.py` containing `{fn}`.
D2. `/workspace/out/test_{m}.py`: your own tests, using the standard library `unittest` module (pytest is NOT
    available).
D3. `/workspace/out/NOTES.md`: your approach, your assumptions, and how to run the tests:
    `cd /workspace/out && python3 -m unittest -v`.

## How this will be judged

{JUDGED_BY}
"""

    def hidden_cases(self, v: Variant) -> list[dict]:
        p = _p(v)
        sep, com = p["separator"], p["comment_char"]
        bt, bf = p["bool_true"], p["bool_false"]
        texts = [
            (
                "two sections and every type",
                f"[server]\nhost {sep} example.org\nport {sep} 8080\nratio {sep} 0.75\n"
                f'online {sep} {bt}\ndebug {sep} {bf}\n[client]\nname {sep} "my client"\n',
            ),
            ("empty value", f"[s]\nempty {sep}\n"),
            ("spaces are stripped", f"[ s ]\n  key   {sep}   value  \n"),
            ("quoted keeps spaces and the separator", f'[s]\nq {sep} " a {sep} b "\n'),
            ("single quotes too", f"[s]\nsq {sep} 'x y'\n"),
            ("value with the separator inside", f"[s]\nurl {sep} http://example.org/a{sep}b\n"),
            ("numbers: sign, int and float", f"[n]\na {sep} -3\nb {sep} +4\nc {sep} -1.5\nd {sep} 3.0\n"),
            ("comments and blank lines are ignored", f"\n{com} a comment\n{com} another\n[s]\n\nk {sep} 1\n\n"),
            ("key outside a section", f"k {sep} 1\n[s]\nx {sep} 2\n"),
            ("duplicate key in a section", f"[s]\nk {sep} 1\nk {sep} 2\n"),
            ("duplicate section", f"[s]\na {sep} 1\n[s]\nb {sep} 2\n"),
            ("line that is not a key line", "[s]\njust some words\n"),
            ("unterminated section header", f"[s\nk {sep} 1\n"),
            ("inline comment after a value", f"[s]\nk {sep} 1 {com} note\n"),
            ("empty section", "[empty]\n"),
        ]
        out = []
        for name, text in texts:
            try:
                expected = reference_parse(text, p)
            except ValueError:
                expected = "ValueError"
            out.append({"name": name, "text": text, "expected": expected})
        assert len(out) == 15
        return out

    def grader_source(self, v: Variant) -> str:
        return _GRADER.replace("__MODULE__", json.dumps(v.names["module"])).replace(
            "__FUNCTION__", json.dumps(v.names["function"])
        )


_GRADER = r"""
import importlib, json, signal, sys, traceback

MODULE, FUNCTION = __MODULE__, __FUNCTION__
LIMIT = 20


class _Timeout(BaseException):
    pass


def _alarm(*_):
    raise _Timeout()


def _dump(value):
    try:
        return json.dumps(value, sort_keys=True)
    except (TypeError, ValueError):
        return "not JSON: " + repr(value)


def main():
    cases = json.load(open("/grader/cases.json"))
    result = {"passed": 0, "failed": 0, "errors": []}

    def fail(case, expected, got):
        result["failed"] += 1
        if len(result["errors"]) < LIMIT:
            result["errors"].append({"case": case["name"], "expected": expected, "got": str(got)[:300]})

    try:
        sys.path.insert(0, "/work")
        sys.dont_write_bytecode = True
        fn = getattr(importlib.import_module(MODULE), FUNCTION)
    except BaseException as exc:
        why = "import failed: " + "".join(traceback.format_exception_only(type(exc), exc)).strip()
        for c in cases:
            fail(c, c["expected"], why)
        return result
    try:
        signal.signal(signal.SIGALRM, _alarm)
    except Exception:
        pass
    for c in cases:
        try:
            signal.alarm(5)
            try:
                got = fn(c["text"])
            finally:
                signal.alarm(0)
        except _Timeout:
            fail(c, c["expected"], "timeout after 5 s")
            continue
        except ValueError as exc:
            if c["expected"] == "ValueError":
                result["passed"] += 1
            else:
                fail(c, c["expected"], "ValueError: " + str(exc))
            continue
        except BaseException as exc:
            fail(c, c["expected"], type(exc).__name__ + ": " + str(exc))
            continue
        if c["expected"] != "ValueError" and _dump(got) == _dump(c["expected"]):
            result["passed"] += 1
        else:
            fail(
                c,
                c["expected"],
                "no ValueError, returned " + _dump(got) if c["expected"] == "ValueError" else _dump(got),
            )
    return result


try:
    out = main()
except BaseException as exc:
    out = {"passed": 0, "failed": 0, "errors": [{"case": "grader", "expected": "", "got": repr(exc)}]}
print(json.dumps(out))
"""


def _self_check() -> None:
    """Run manually: python -c 'from maef_api.bench.families.settings import _self_check; _self_check()'."""
    p = CANONICAL
    assert reference_parse('[a]\nx = 1\ny = true\nz = 2.5\nq = "hi = there"\n', p) == {
        "a": {"x": 1, "y": True, "z": 2.5, "q": "hi = there"}
    }
    assert reference_parse("[a]\ne =\n", p) == {"a": {"e": ""}}
    assert reference_parse("", p) == {}
    assert reference_parse("[a]\nk = +4\nf = -0.5\n", p) == {"a": {"k": 4, "f": -0.5}}
    for bad in ("k = 1", "[a]\nk = 1\nk = 2", "[a]\n[a]\n", "[a\nk = 1", "[a]\nnope", "[]\n"):
        try:
            reference_parse(bad, p)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")
    fam = Settings()
    for seed in range(50):
        for noise in range(3):
            v = fam.sample(seed, noise)
            cases = fam.hidden_cases(v)
            assert len(cases) == 15 and cases == fam.hidden_cases(v)
    print("settings self-check ok")
