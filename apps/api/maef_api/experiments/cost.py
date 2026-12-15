"""What an experiment will cost, before it runs and while it runs. Prices live on model profiles (`Pricing`).

Token counts in this codebase: `input_tokens` INCLUDES cache reads and cache writes (every adapter
normalises to that), so a call's cost is the non-cached input at the input price, plus cache reads and writes
at their own prices (the input price when none is set), plus output at the output price. Reasoning tokens are
part of the output count. Nothing is counted twice.

The estimate rests on one of four bases per arm, from best to worst:
- history: at least `MIN_HISTORY` finished runs with the same agent definition and model profile, priced at
  their mean input and output tokens;
- worst_case: the budget's reservation (what admission would hold), every token priced at the dearest of all the
  profile's set prices (input, output and the cache prices). An upper bound, usually far above the real cost;
- free: a local model (`none:local`) or a profile priced at zero, so $0;
- unknown: the profile has no pricing; the total is then unknown too.
"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from ..bench.suites import require_family
from ..models import ModelEndpointProfile, Pricing
from .spec import ExperimentSpec, ResolvedArm

MIN_HISTORY = 3
HISTORY_LIMIT = 50

PriceKind = Literal["free", "priced", "unknown"]
Basis = Literal["history", "worst_case", "free", "unknown"]
# (definition_digest, profile_digest) -> [{"input_tokens": int, "output_tokens": int}, ...] (`Ledger.token_history`)
HistoryLookup = Callable[[str, str], list[dict]]


def _prices(pricing: Pricing) -> list[float]:
    return [
        p
        for p in (
            pricing.input_usd_per_mtok,
            pricing.output_usd_per_mtok,
            pricing.cache_read_usd_per_mtok,
            pricing.cache_write_usd_per_mtok,
        )
        if p is not None
    ]


def price_kind(profile: ModelEndpointProfile) -> PriceKind:
    """free: a local endpoint (`none:local`) or every set price is 0; priced: has pricing; else unknown."""
    if profile.credential_ref == "none:local":
        return "free"
    if profile.pricing is None:
        return "unknown"
    return "free" if all(p == 0 for p in _prices(profile.pricing)) else "priced"


def max_price_per_mtok(profile: ModelEndpointProfile) -> float | None:
    """The dearest per-million-token price of the profile: 0 for a free one, None when unknown."""
    kind = price_kind(profile)
    if kind == "free":
        return 0.0
    if kind == "unknown" or profile.pricing is None:
        return None
    return max(_prices(profile.pricing))


def cost_of(tokens: dict[str, int], pricing: Pricing | None) -> float:
    """Dollars for token counts with keys input, output, cache_read, cache_write (missing keys are 0).
    `input` includes the cache parts; the cache parts are charged at their own price (the input price when
    unset) and only the rest at the input price. No pricing costs 0 (callers use `price_kind` first)."""
    if pricing is None:
        return 0.0
    cache_read = tokens.get("cache_read", 0)
    cache_write = tokens.get("cache_write", 0)
    plain = max(0, tokens.get("input", 0) - cache_read - cache_write)
    read_price = (
        pricing.input_usd_per_mtok if pricing.cache_read_usd_per_mtok is None else pricing.cache_read_usd_per_mtok
    )
    write_price = (
        pricing.input_usd_per_mtok if pricing.cache_write_usd_per_mtok is None else pricing.cache_write_usd_per_mtok
    )
    return (
        plain * pricing.input_usd_per_mtok
        + cache_read * read_price
        + cache_write * write_price
        + tokens.get("output", 0) * pricing.output_usd_per_mtok
    ) / 1_000_000


def reservation_usd(reserved_tokens: int, profile: ModelEndpointProfile) -> float:
    """The most `reserved_tokens` can cost: all of them at the dearer price. 0 for a free profile.
    Raises ValueError for an unknown price (callers refuse unknown prices before they get here)."""
    price = max_price_per_mtok(profile)
    if price is None:
        raise ValueError(f"profile {profile.id} has no pricing")
    return reserved_tokens * price / 1_000_000


def pricer(profiles: dict[str, ModelEndpointProfile]) -> Callable[[str, dict[str, int]], float]:
    """The `price(arm, tokens)` callback `Ledger.experiment_spend` takes. An arm with no profile costs 0."""

    def price(arm: str, tokens: dict[str, int]) -> float:
        profile = profiles.get(arm)
        return cost_of(tokens, profile.pricing) if profile is not None else 0.0

    return price


@dataclass
class ArmEstimate:
    arm: str
    runs: int
    basis: Basis
    tokens_per_run: dict[str, int] | None  # {"input", "output"}
    usd_per_run: float | None
    usd: float | None
    local: bool = False  # for a free arm: True for a local model, False for a remote one priced at $0


@dataclass
class Estimate:
    arms: list[ArmEstimate]
    total_usd: float | None  # None when any arm's price is unknown
    notes: list[str] = field(default_factory=list)
    judge_usd: float | None = None  # the part of total_usd that is judge model calls (suite graded by a judge)

    def to_dict(self) -> dict:
        return asdict(self)


def _task_bytes(spec: ExperimentSpec) -> int:
    """The longest rendered task over the spec's seeds and noise levels, in bytes."""
    family = require_family(spec.task.family, spec._root)
    return max(
        len(family.render_task(family.sample(seed, noise)).encode())
        for seed in spec.planned_seeds()
        for noise in spec.task.noise_levels
    )


def estimate(
    spec: ExperimentSpec,
    arms: list[ResolvedArm],
    profiles: dict[str, ModelEndpointProfile],
    history: HistoryLookup | None = None,
) -> Estimate:
    from ..ledger import worst_case_tokens  # ledger imports experiments' types, so import late

    runs = len(spec.planned_seeds()) * len(spec.task.noise_levels) * spec.repeats
    prompt_bytes = _task_bytes(spec)
    entries: list[ArmEstimate] = []
    notes: list[str] = []
    for arm in arms:
        profile = profiles[arm.name]
        kind = price_kind(profile)
        if kind == "free":
            local = profile.credential_ref == "none:local"
            entries.append(ArmEstimate(arm.name, runs, "free", None, 0.0, 0.0, local))
            continue
        if kind == "unknown" or profile.pricing is None:
            entries.append(ArmEstimate(arm.name, runs, "unknown", None, None, None))
            notes.append(f"arm {arm.name}: model profile {profile.id} has no pricing, so its cost is unknown")
            continue
        past = history(arm.definition_digest, arm.profile_digest) if history is not None else []
        if len(past) >= MIN_HISTORY:
            tokens = {
                "input": round(sum(p["input_tokens"] for p in past) / len(past)),
                "output": round(sum(p["output_tokens"] for p in past) / len(past)),
            }
            per_run = cost_of(tokens, profile.pricing)
            entries.append(ArmEstimate(arm.name, runs, "history", tokens, per_run, per_run * runs))
            continue
        budget = arm.budget
        reserve = min(budget.max_tokens, worst_case_tokens(budget, profile.max_output_tokens, prompt_bytes))
        out = min(reserve, budget.max_turns * profile.max_output_tokens)
        per_run = reserve * max(_prices(profile.pricing)) / 1_000_000
        entries.append(
            ArmEstimate(arm.name, runs, "worst_case", {"input": reserve - out, "output": out}, per_run, per_run * runs)
        )
    if any(e.basis == "worst_case" for e in entries):
        notes.append(
            "worst_case is an upper bound: the budget's reservation, every token at the dearest set price; "
            f"history (at least {MIN_HISTORY} finished runs of the same agent and profile) gives a closer figure"
        )
    total = None if any(e.usd is None for e in entries) else sum(e.usd or 0.0 for e in entries)
    judge_usd = _judge_usd(spec, runs, notes)
    if judge_usd is not None and total is not None:
        total += judge_usd
    elif judge_usd is None and _judge_spec(spec) is not None:
        total = None
    return Estimate(entries, total, notes, judge_usd)


def _judge_spec(spec: ExperimentSpec) -> dict | None:
    family = require_family(spec.task.family, spec._root)
    return getattr(family, "judge_spec", None)


def _judge_usd(spec: ExperimentSpec, runs: int, notes: list[str]) -> float | None:
    """The judge's share of the estimate when the suite is graded by a judge model: one call per case answered, times
    `repeats`. Input is the rubric, the case and an answer at the grader's cap, output the judge's output cap, all
    at the profile's dearest price: an upper bound. None when the suite has no judge or the price is unknown."""
    from ..bench.judge import JUDGE_MAX_OUTPUT_TOKENS, SYSTEM
    from ..registry import ModelProfileRegistry

    judge = _judge_spec(spec)
    if judge is None or spec._root is None:
        return None
    family = require_family(spec.task.family, spec._root)
    notes.append(
        f"judge grading adds model calls (profile {judge['profile']}, repeats {judge['repeats']}); "
        "it is noisy, and its tokens are counted apart from the agent's"
    )
    profile = ModelProfileRegistry(Path(spec._root) / "model-profiles").get_profile(judge["profile"])
    if profile is None or price_kind(profile) == "unknown":
        notes.append(f"judge profile {judge['profile']} has no pricing, so the judge's cost is unknown")
        return None
    price = max_price_per_mtok(profile) or 0.0
    from ..bench.task_graders import MAX_ANSWER_CHARS

    in_tokens = (len(SYSTEM) + len(judge["rubric"]) + _task_bytes(spec) + MAX_ANSWER_CHARS) // 4 + 200
    out_tokens = min(profile.max_output_tokens, JUDGE_MAX_OUTPUT_TOKENS)
    calls = runs * family.cases_per_run * judge["repeats"]
    return calls * (in_tokens + out_tokens) * price / 1_000_000


def _usd(value: float) -> str:
    return f"${value:,.4f}" if value < 1 else f"${value:,.2f}"


def render(est: Estimate) -> str:
    lines = ["estimated cost:"]
    for e in est.arms:
        head = f"  {e.arm}: {e.runs} runs, "
        if e.basis == "free":
            lines.append(head + ("free (local model): $0" if e.local else "free (priced at $0): $0"))
        elif e.basis == "unknown" or e.usd is None or e.usd_per_run is None:
            lines.append(head + "unknown (basis: unknown; see notes)")
        else:
            tokens = e.tokens_per_run or {}
            lines.append(
                head
                + f"{_usd(e.usd)} (basis: {e.basis}; {_usd(e.usd_per_run)} per run, "
                + f"{tokens.get('input', 0)} in / {tokens.get('output', 0)} out tokens per run)"
            )
    if est.judge_usd is not None:
        lines.append(f"  judge model calls: up to {_usd(est.judge_usd)} (included in the total)")
    if est.total_usd is None:
        lines.append("total: unknown (an arm or the judge has no price)")
    else:
        lines.append(f"total: {_usd(est.total_usd)}")
    lines.extend(f"note: {n}" for n in est.notes)
    return "\n".join(lines)


def confirm_estimate(est: Estimate, *, yes: bool, input_fn: Callable[[str], str] = input) -> bool:
    """True when `yes` is set (nothing printed); otherwise print the estimate and ask `Proceed? [y/N]`."""
    if yes:
        return True
    print(render(est))
    return input_fn("Proceed? [y/N] ").strip().lower() in ("y", "yes")


__all__ = [
    "HISTORY_LIMIT",
    "MIN_HISTORY",
    "ArmEstimate",
    "Estimate",
    "HistoryLookup",
    "confirm_estimate",
    "cost_of",
    "estimate",
    "max_price_per_mtok",
    "price_kind",
    "pricer",
    "render",
    "reservation_usd",
]
