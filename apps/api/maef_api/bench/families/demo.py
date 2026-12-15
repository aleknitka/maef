"""`demo`: a tiny sums quiz for `maef demo`. It is a DEMO family: it needs no container, and nothing in it measures a
real agent. Each task is six short addition questions; the answer is checked against the sums computed here.

Noise level = how many numbers each question adds up (3, 4 or 5), so a higher level is a harder variant. The family
exists so the demo's fake model (`adapters/demo.py`) has something to answer and a grader has something to check.
"""

import inspect
import random

from .base import Variant

QUESTIONS = 6


def _sums(v: Variant) -> list[list[int]]:
    rng = random.Random(f"demo:{v.seed}:{v.noise}")  # noqa: S311  seeded generator for a reproducible demo; not security-sensitive
    return [[rng.randint(10, 99) for _ in range(3 + v.noise)] for _ in range(QUESTIONS)]


def grade_answers(text: str, cases: list) -> dict:
    """Score an answer text against {"name", "expected"} cases. Lines look like `Q3: 217`. Stdlib only, never raises."""
    import re

    given = {}
    for line in str(text).splitlines():
        m = re.match(r"^\s*(Q\d+)\s*[:=]\s*(-?\d+)\s*$", line)
        if m:
            given[m.group(1)] = int(m.group(2))
    errors, passed = [], 0
    for case in cases:
        got = given.get(case["name"])
        if got == case["expected"]:
            passed += 1
        else:
            errors.append({"case": case["name"], "expected": case["expected"], "got": got})
    return {"passed": passed, "failed": len(cases) - passed, "total": len(cases), "errors": errors}


class Demo:
    id = "demo"
    noise_levels = (0, 1, 2)

    def sample(self, seed: int, noise: int) -> Variant:
        return Variant(family=self.id, seed=seed, noise=noise)

    def render_task(self, v: Variant) -> str:
        lines = [f"Q{i}: " + " + ".join(str(n) for n in row) for i, row in enumerate(_sums(v), 1)]
        return (
            "# Demo task: add up some numbers\n\n"
            "This is the MAEF demo quiz. Work out each sum and answer with one line per question, "
            "written exactly like `Q1: 123`.\n\n" + "\n".join(lines) + "\n"
        )

    def hidden_cases(self, v: Variant) -> list[dict]:
        return [{"name": f"Q{i}", "expected": sum(row)} for i, row in enumerate(_sums(v), 1)]

    def grader_source(self, v: Variant) -> str:
        """A real stdlib script, though `maef demo` grades in-process and never needs it."""
        return (
            "import json\n"
            "from pathlib import Path\n\n"
            + inspect.getsource(grade_answers)
            + "\n\ncases = json.loads(Path('/grader/cases.json').read_text())\n"
            "out = Path('/work/output.md')\n"
            "print(json.dumps(grade_answers(out.read_text() if out.exists() else '', cases)))\n"
        )


__all__ = ["Demo", "grade_answers"]
