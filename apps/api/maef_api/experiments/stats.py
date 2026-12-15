"""Paired statistics for comparing experiment arms. Pure functions, standard library only, no I/O.

Models are non-deterministic, so arms are compared PAIRED on the same task instance, with honest intervals.

- Pairing unit: the task instance `(seed, noise)`. Within an instance and arm the repeats are averaged first;
  that instance mean is what gets paired. Only instances where both arms have at least one value are used
  (complete pairs); the rest are counted in `dropped`. `None` values are skipped and counted.
- Effect: d_i = other_i - baseline_i; `diff.mean` = mean(d).
- Intervals: percentile bootstrap resampling INSTANCES (not repeats) with replacement, `n_boot` times, using
  `random.Random(seed)`. The percentile definition is numpy's default `linear` method: for sorted values x of
  length B and quantile q, position h = q * (B - 1), result x[floor(h)] + (h - floor(h)) * (x[ceil(h)] -
  x[floor(h)]). The interval is the (1-ci)/2 and 1-(1-ci)/2 quantiles. Per-arm intervals use the same
  resampled instance indices for both arms, in a separate random stream.
- `d_z` = mean(d) / sd(d), sd with ddof=1 (the paired Cohen's d; the paired t statistic is d_z * sqrt(n)).
  If sd(d) == 0 (`zero_variance` is True): 0.0 when mean(d) == 0, otherwise None (the effect is undefined as a
  ratio; infinity is not valid JSON). None also when n_pairs < 2.
- `risk_difference` (binary metrics only): with 0/1 data and repeats averaged, instance means are pass rates,
  so it is the mean difference of pass rates: the same numbers as `diff`, labelled.
- `p_value`: two-sided paired sign-flip permutation test on d_i with statistic |mean(d)|. Exact (all 2^n sign
  patterns) when n_pairs <= 16; otherwise Monte Carlo with `n_boot` random sign flips (separate stream
  `random.Random(f"{seed}:perm")`) and the +1 correction (count + 1) / (n + 1).
- `compare_all` adjusts p-values across all comparisons in the report with Holm-Bonferroni.
- Verdict (alpha = 1 - ci): a directional verdict ("better"/"worse", or "higher"/"lower" when `higher_is_better`
  is None) needs the bootstrap CI to exclude 0 AND the p-value to be <= alpha. In `compare` alone that is
  `p_value`; in `compare_all` it is the Holm-adjusted `p_adjusted`, so many arms x metrics cannot manufacture
  a "better". Otherwise the verdict is "within_noise" (or "insufficient_data" when n_pairs < 2).
  `verdict_reason` explains a non-directional verdict, and is None when the verdict is directional:
  "interval_covers_zero" (CI contains 0), "interval_and_test_disagree" (single `compare`: CI excludes 0 but
  p_value > alpha), "not_significant_after_correction" (`compare_all`: CI excludes 0 but p_adjusted > alpha),
  "insufficient_pairs" (n_pairs < 2).
- Validation: `n_boot` < 1, `ci` outside (0, 1), or `binary=True` with a value outside {0, 1} raise ValueError.
- Reproducibility: instances are sorted before resampling, so input order never matters; every result echoes
  `boot_seed` and `n_boot`.
"""

import hashlib
import math
import random
import statistics
from dataclasses import asdict, dataclass, field, replace
from typing import Any

EXACT_MAX_PAIRS = 16
# Relative tolerance when counting permutation statistics "as extreme as" the observed one (float sums).
_TIE_RTOL = 1e-12


@dataclass(frozen=True)
class Observation:
    arm: str
    seed: int
    noise: int
    repeat: int
    value: float | None


@dataclass(frozen=True)
class Interval:
    mean: float | None
    ci_low: float | None
    ci_high: float | None


@dataclass(frozen=True)
class ArmStats:
    mean: float | None
    ci_low: float | None
    ci_high: float | None
    n_instances: int
    n_obs: int
    repeat_sd: float | None


@dataclass(frozen=True)
class Dropped:
    baseline_only: int
    other_only: int
    none_values: int


@dataclass(frozen=True)
class Comparison:
    metric: str
    baseline: str
    other: str
    n_pairs: int
    dropped: Dropped
    arms: dict[str, ArmStats]
    diff: Interval
    d_z: float | None
    zero_variance: bool
    risk_difference: Interval | None
    p_value: float | None
    p_adjusted: float | None
    verdict: str
    verdict_reason: str | None
    wording: str
    boot_seed: int
    n_boot: int
    ci: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Report:
    arms: list[str]
    n_comparisons: int
    comparisons: list[Comparison] = field(default_factory=list)
    n_boot: int = 0
    boot_seed: int = 0
    ci: float = 0.95

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def percentile(sorted_xs: list[float], q: float) -> float:
    """numpy's default (`linear`) percentile of already-sorted values; `q` in [0, 1]."""
    h = q * (len(sorted_xs) - 1)
    lo = math.floor(h)
    hi = math.ceil(h)
    frac = h - lo
    a, b = sorted_xs[lo], sorted_xs[hi]
    return a + (b - a) * frac


def _mean(xs: list[float]) -> float:
    return math.fsum(xs) / len(xs)


def _instance_means(obs: list[Observation], arm: str) -> tuple[dict[tuple[int, int], list[float]], int]:
    groups: dict[tuple[int, int], list[float]] = {}
    nones = 0
    for o in obs:
        if o.arm != arm:
            continue
        if o.value is None:
            nones += 1
            continue
        groups.setdefault((o.seed, o.noise), []).append(float(o.value))
    return groups, nones


def _boot_means(rng: random.Random, series: list[list[float]], n: int, n_boot: int) -> list[list[float]]:
    """Resample instance indices n_boot times; return per-series sorted bootstrap means."""
    out: list[list[float]] = [[] for _ in series]
    rng_range = range(n)
    for _ in range(n_boot):
        idx = rng.choices(rng_range, k=n)
        for k, s in enumerate(series):
            out[k].append(sum(s[i] for i in idx) / n)
    for o in out:
        o.sort()
    return out


def _r(x: float | None) -> float | None:
    """A statistic rounded to 12 significant digits: floating-point arithmetic differs in the last bits
    between Python versions, and a report must not change with the interpreter that generated it."""
    return None if x is None else float(f"{x:.12g}")


def _interval(sorted_boot: list[float], mean: float, ci: float) -> Interval:
    alpha = (1.0 - ci) / 2.0
    return Interval(_r(mean), _r(percentile(sorted_boot, alpha)), _r(percentile(sorted_boot, 1.0 - alpha)))


def _perm_p(d: list[float], n_boot: int, seed: int) -> float:
    n = len(d)
    observed = abs(sum(d) / n)
    tol = _TIE_RTOL * max(1.0, sum(abs(x) for x in d))
    threshold = observed * n - tol  # compare |sum| to avoid dividing every pattern
    if n <= EXACT_MAX_PAIRS:
        sums = [0.0]
        for x in d:
            sums = [s + x for s in sums] + [s - x for s in sums]
        count = sum(1 for s in sums if abs(s) >= threshold)
        return count / len(sums)
    rng = random.Random(f"{seed}:perm")  # noqa: S311 - statistics, not security
    count = 0
    for _ in range(n_boot):
        s = sum(x if rng.random() < 0.5 else -x for x in d)
        if abs(s) >= threshold:
            count += 1
    return (count + 1) / (n_boot + 1)


def _fmt(x: float) -> str:
    s = f"{abs(x):.2f}"
    if float(s) == 0:
        return "0.00"
    return ("+" if x > 0 else "\u2212") + s


def _decide(
    diff: Interval, p: float | None, higher_is_better: bool | None, alpha: float, *, corrected: bool
) -> tuple[str, str | None]:
    """(verdict, verdict_reason) from the interval and the (adjusted, if `corrected`) p-value."""
    if diff.mean is None or diff.ci_low is None or diff.ci_high is None or p is None:
        return "insufficient_data", "insufficient_pairs"
    if diff.ci_low <= 0.0 <= diff.ci_high:
        return "within_noise", "interval_covers_zero"
    if p > alpha:
        return "within_noise", "not_significant_after_correction" if corrected else "interval_and_test_disagree"
    if higher_is_better is None:
        return ("higher" if diff.mean > 0 else "lower"), None
    return ("better" if (diff.mean > 0) == higher_is_better else "worse"), None


def _wording(
    c_metric: str,
    baseline: str,
    other: str,
    n: int,
    ci: float,
    diff: Interval,
    verdict: str,
    why: str | None = None,
    n_comparisons: int | None = None,
) -> str:
    head = f"{other} vs {baseline} on {c_metric}: "
    if verdict == "insufficient_data":
        return f"{head}insufficient data (n={n} instance{'s' if n != 1 else ''}, need at least 2)"
    if diff.mean is None or diff.ci_low is None or diff.ci_high is None:
        raise ValueError("wording needs a complete interval")
    interval = f"({ci * 100:g}% CI {_fmt(diff.ci_low)} to {_fmt(diff.ci_high)})"
    if verdict != "within_noise":
        tail = verdict
    elif why == "not_significant_after_correction" and n_comparisons is not None and n_comparisons > 1:
        tail = f"within noise after correction for {n_comparisons} comparisons"
    elif why == "interval_and_test_disagree":
        tail = "within noise (interval excludes 0 but the permutation test is not significant)"
    else:
        tail = "within noise"
    return f"{head}{_fmt(diff.mean)} {interval}, {tail} (n={n} instances)"


def _validate(n_boot: int, ci: float) -> None:
    if n_boot < 1:
        raise ValueError(f"n_boot must be >= 1, got {n_boot}")
    if not 0.0 < ci < 1.0:
        raise ValueError(f"ci must be in (0, 1), got {ci}")


def compare(
    obs: list[Observation],
    baseline: str,
    other: str,
    *,
    metric: str,
    higher_is_better: bool | None,
    binary: bool = False,
    n_boot: int = 10_000,
    seed: int = 0,
    ci: float = 0.95,
) -> Comparison:
    """Paired comparison of `other` against `baseline` on one metric. See the module docstring."""
    _validate(n_boot, ci)
    if binary:
        for o in obs:
            if o.arm in (baseline, other) and o.value is not None and o.value not in (0, 1):
                raise ValueError(f"binary metric {metric!r} has non-0/1 value {o.value!r}")
    base_groups, base_nones = _instance_means(obs, baseline)
    oth_groups, oth_nones = _instance_means(obs, other)
    keys = sorted(set(base_groups) & set(oth_groups))
    n = len(keys)
    dropped = Dropped(
        baseline_only=len(set(base_groups) - set(oth_groups)),
        other_only=len(set(oth_groups) - set(base_groups)),
        none_values=base_nones + oth_nones,
    )
    b = [_mean(base_groups[k]) for k in keys]
    o = [_mean(oth_groups[k]) for k in keys]
    d = [oi - bi for oi, bi in zip(o, b, strict=True)]

    def arm_stats(groups: dict[tuple[int, int], list[float]], inst: list[float]) -> ArmStats:
        variances = [statistics.variance(groups[k]) for k in keys if len(groups[k]) >= 2]
        return ArmStats(
            mean=_r(_mean(inst)) if n else None,
            ci_low=None,
            ci_high=None,
            n_instances=n,
            n_obs=sum(len(groups[k]) for k in keys),
            repeat_sd=_r(math.sqrt(_mean(variances))) if variances else None,
        )

    arms = {baseline: arm_stats(base_groups, b), other: arm_stats(oth_groups, o)}

    if n < 2:
        diff = Interval(_r(_mean(d)) if n else None, None, None)
        verdict, why = "insufficient_data", "insufficient_pairs"
        return Comparison(
            metric=metric,
            baseline=baseline,
            other=other,
            n_pairs=n,
            dropped=dropped,
            arms=arms,
            diff=diff,
            d_z=None,
            zero_variance=False,
            risk_difference=Interval(diff.mean, None, None) if binary else None,
            p_value=None,
            p_adjusted=None,
            verdict=verdict,
            verdict_reason=why,
            wording=_wording(metric, baseline, other, n, ci, diff, verdict, why),
            boot_seed=seed,
            n_boot=n_boot,
            ci=ci,
        )

    mean_d = _mean(d)
    (d_boot,) = _boot_means(random.Random(seed), [d], n, n_boot)  # noqa: S311 - statistics, not security
    diff = _interval(d_boot, mean_d, ci)
    arm_boot = _boot_means(random.Random(f"{seed}:arm"), [b, o], n, n_boot)  # noqa: S311 - statistics, not security
    for name, boot, inst in ((baseline, arm_boot[0], b), (other, arm_boot[1], o)):
        iv = _interval(boot, _mean(inst), ci)
        arms[name] = replace(arms[name], ci_low=iv.ci_low, ci_high=iv.ci_high)

    sd_d = statistics.stdev(d)
    zero_variance = sd_d == 0
    d_z = _r((0.0 if mean_d == 0 else None) if zero_variance else mean_d / sd_d)

    p_value = _r(_perm_p(d, n_boot, seed))
    verdict, why = _decide(diff, p_value, higher_is_better, 1.0 - ci, corrected=False)

    return Comparison(
        metric=metric,
        baseline=baseline,
        other=other,
        n_pairs=n,
        dropped=dropped,
        arms=arms,
        diff=diff,
        d_z=d_z,
        zero_variance=zero_variance,
        risk_difference=replace(diff) if binary else None,
        p_value=p_value,
        p_adjusted=None,
        verdict=verdict,
        verdict_reason=why,
        wording=_wording(metric, baseline, other, n, ci, diff, verdict, why),
        boot_seed=seed,
        n_boot=n_boot,
        ci=ci,
    )


def common_arm_stats(
    obs: list[Observation], arms: list[str], *, n_boot: int = 10_000, seed: int = 0, ci: float = 0.95
) -> tuple[dict[str, ArmStats], int]:
    """Per-arm stats over the COMMON instances: those where every arm in `arms` has at least one value (repeats
    averaged first, as in `compare`). -> ({arm: ArmStats}, dropped), `dropped` counting instances that some arm
    has but not all. The interval is the same seeded bootstrap `compare` uses for an arm (one stream over the
    common instances, shared by all arms), so for two arms the numbers equal the ones in their comparison. The
    result does not depend on the order of `arms`. With fewer than 2 common instances there is a mean but no
    interval."""
    groups = {a: _instance_means(obs, a)[0] for a in arms}
    keysets = [set(g) for g in groups.values()]
    keys = sorted(set.intersection(*keysets)) if keysets else []
    dropped = len(set.union(*keysets)) - len(keys) if keysets else 0
    n = len(keys)
    out: dict[str, ArmStats] = {}
    inst = {a: [_mean(groups[a][k]) for k in keys] for a in arms}
    boot: dict[str, list[float]] = {}
    if n >= 2:
        names = sorted(arms)
        boots = _boot_means(random.Random(f"{seed}:arm"), [inst[a] for a in names], n, n_boot)  # noqa: S311
        boot = dict(zip(names, boots, strict=True))
    for a in arms:
        variances = [statistics.variance(groups[a][k]) for k in keys if len(groups[a][k]) >= 2]
        iv = _interval(boot[a], _mean(inst[a]), ci) if a in boot else None
        out[a] = ArmStats(
            mean=_r(_mean(inst[a])) if n else None,
            ci_low=iv.ci_low if iv else None,
            ci_high=iv.ci_high if iv else None,
            n_instances=n,
            n_obs=sum(len(groups[a][k]) for k in keys),
            repeat_sd=_r(math.sqrt(_mean(variances))) if variances else None,
        )
    return out, dropped


def holm_adjust(ps: list[float | None]) -> list[float | None]:
    """Holm-Bonferroni adjusted p-values (step-down, monotone, capped at 1). `None` entries are skipped and do
    not count toward the number of tests."""
    idx = sorted((i for i, p in enumerate(ps) if p is not None), key=lambda i: ps[i] or 0.0)
    m = len(idx)
    out: list[float | None] = [None] * len(ps)
    running = 0.0
    for rank, i in enumerate(idx):
        p = ps[i]
        if p is None:
            raise ValueError("unreachable")
        running = max(running, min(1.0, (m - rank) * p))
        out[i] = running
    return out


def derive_seed(seed: int, metric: str, other: str) -> int:
    """Deterministic per-comparison bootstrap seed (sha256, not the randomised `hash()`)."""
    digest = hashlib.sha256(f"{seed}|{metric}|{other}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def compare_all(
    obs_by_metric: dict[str, list[Observation]],
    arms_in_order: list[str],
    metric_info: dict[str, tuple[bool | None, bool]],
    *,
    n_boot: int = 10_000,
    seed: int = 0,
    ci: float = 0.95,
) -> Report:
    """Compare every non-baseline arm (the baseline is `arms_in_order[0]`) to the baseline on every metric, then
    Holm-Bonferroni adjust the p-values across all comparisons (`p_adjusted`)."""
    _validate(n_boot, ci)
    baseline = arms_in_order[0]
    comps: list[Comparison] = []
    for metric, obs in obs_by_metric.items():
        hib, binary = metric_info[metric]
        for other in arms_in_order[1:]:
            comps.append(
                compare(
                    obs,
                    baseline,
                    other,
                    metric=metric,
                    higher_is_better=hib,
                    binary=binary,
                    n_boot=n_boot,
                    seed=derive_seed(seed, metric, other),
                    ci=ci,
                )
            )
    adjusted = holm_adjust([c.p_value for c in comps])
    total = len(comps)
    final: list[Comparison] = []
    for c, a in zip(comps, adjusted, strict=True):
        hib = metric_info[c.metric][0]
        verdict, why = _decide(c.diff, a, hib, 1.0 - ci, corrected=True)
        final.append(
            replace(
                c,
                p_adjusted=a,
                verdict=verdict,
                verdict_reason=why,
                wording=_wording(c.metric, c.baseline, c.other, c.n_pairs, ci, c.diff, verdict, why, total),
            )
        )
    comps = final
    return Report(
        arms=list(arms_in_order),
        n_comparisons=len(comps),
        comparisons=comps,
        n_boot=n_boot,
        boot_seed=seed,
        ci=ci,
    )
