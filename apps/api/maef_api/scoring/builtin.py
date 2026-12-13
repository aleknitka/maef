"""The v1 metrics, moved from the ad-hoc code in the experiment report and the benchmark grader.

Each reads only `RunData`, so a rescore needs no sandbox and no model. Numbers match what the experiment
report computed before the registry existed.
"""

from datetime import datetime

from ..bench import trace
from .registry import RunData, metric


def _usage(data: RunData) -> list[dict]:
    return [e.get("payload") or {} for e in data.events if e.get("type") == "usage.recorded"]


def _int(payload: dict, key: str) -> int:
    value = payload.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _tokens(data: RunData) -> dict[str, int]:
    """Summed over the run's usage.recorded events; `input` includes the cache parts (see experiments/cost.py)."""
    usage = _usage(data)
    return {
        "input": sum(_int(p, "input_tokens") for p in usage),
        "output": sum(_int(p, "output_tokens") for p in usage),
        "cache_read": sum(_int(p, "cache_read_tokens") for p in usage),
        "cache_write": sum(_int(p, "cache_write_tokens") for p in usage),
    }


@metric("success", 1, "outcome", "1/0", True, "1 when the run ended succeeded, else 0.")
def success(data: RunData) -> float | None:
    return 1.0 if data.run.status == "succeeded" else 0.0


@metric("hidden_pass_rate", 1, "outcome", "ratio", True, "Hidden test cases passed / checked, from the `bench` grade.")
def hidden_pass_rate(data: RunData) -> float | None:
    """passed / (passed + failed) of `grades["bench"]`. None without that grade, when the grader reported an
    error, or when it checked no cases."""
    grade = data.grades.get("bench")
    if not grade or grade.get("error"):
        return None
    passed, failed = int(grade.get("passed", 0)), int(grade.get("failed", 0))
    return passed / (passed + failed) if passed + failed else None


# `bench.trace._verdict` returns one of: "no tests", "tests after code", "test-first (tests never run)",
# "test-first (red→green)", "test-first (red, never green)", "test-first (never red)".
COMPLIANT_VERDICT = "test-first (red→green)"


@metric(
    "tdd_verdict_ok",
    1,
    "process",
    "1/0",
    True,
    "1 when the transcript shows tests written first, seen failing, then passing; else 0.",
)
def tdd_verdict_ok(data: RunData) -> float | None:
    """1 only for the verdict "test-first (red→green)" (tests written before the implementation, the first test
    run failed, a later one passed). Every other verdict scores 0: "no tests", "tests after code",
    "test-first (tests never run)", "test-first (red, never green)" and "test-first (never red)" (the last is
    test-first but proves nothing: conservative). None when the run stored no transcript."""
    rows = data.transcript
    if not rows:
        return None
    return 1.0 if trace.analyse(rows)["verdict"] == COMPLIANT_VERDICT else 0.0


@metric("tokens_total", 1, "efficiency", "tokens", False, "Input plus output tokens over the run's usage events.")
def tokens_total(data: RunData) -> float | None:
    t = _tokens(data)
    return float(t["input"] + t["output"])


@metric(
    "cost_usd",
    1,
    "efficiency",
    "usd",
    False,
    "The provider-reported cost when any usage event carried one, else priced from the model profile.",
)
def cost_usd(data: RunData) -> float | None:
    reported = [p["cost_usd"] for p in _usage(data) if isinstance(p.get("cost_usd"), int | float)]
    if reported:
        return float(sum(reported))
    return data.price(_tokens(data)) if data.price is not None else None


@metric("turns", 1, "efficiency", "count", False, "Number of usage.recorded events (one per model turn).")
def turns(data: RunData) -> float | None:
    return float(len(_usage(data)))


@metric("duration_seconds", 1, "efficiency", "seconds", False, "Seconds from the run's creation to its finish.")
def duration_seconds(data: RunData) -> float | None:
    if data.run.finished_at is None:
        return None
    try:
        return (
            datetime.fromisoformat(data.run.finished_at) - datetime.fromisoformat(data.run.created_at)
        ).total_seconds()
    except ValueError:
        return None
