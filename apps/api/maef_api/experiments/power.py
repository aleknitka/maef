"""Power and sample-size planning from a pilot's variance components.

A pilot gives observations (arm, seed, noise, repeat, value). The between-instance component is the variance
of instance (seed x noise) means beyond the repeat noise; the within-instance component is the repeat variance.
The paired comparison cancels the between-instance part, so its standard error is sqrt(2) * within / sqrt(r)
over n instances. Power uses the normal approximation of the paired test. See docs/STATISTICS.md.
"""

import math
from dataclasses import asdict, dataclass
from statistics import NormalDist

from ..models import ExperimentSlot
from .stats import Observation

MIN_INSTANCES = 6  # below this a sign-flip permutation over n pairs can never reach p <= 0.05 (2/2**n)
MIN_SEEDS = 5  # fewer distinct seeds makes the variance estimate unreliable


@dataclass(frozen=True)
class Components:
    between: float | None  # SD of instance (seed x noise) means beyond repeat noise
    within: float | None  # SD of repeats of one instance
    instances: int
    seeds: int
    repeats: float  # mean repeats per instance
    noise_levels: int
    arms: int
    cost_per_run: float | None = None


def variance_components(observations: list[Observation], cost_per_run: float | None = None) -> Components:
    """Method-of-moments components: pooled repeat variance, and instance-mean variance minus within/repeats."""
    groups: dict[tuple, list[float]] = {}
    for o in observations:
        if o.value is not None:
            groups.setdefault((o.arm, o.seed, o.noise), []).append(o.value)
    num = den = 0.0
    for values in groups.values():
        if len(values) >= 2:
            mean = sum(values) / len(values)
            num += sum((v - mean) ** 2 for v in values)
            den += len(values) - 1
    within_var = num / den if den else None
    within = math.sqrt(within_var) if within_var is not None else None
    means_by_arm: dict[str, list[float]] = {}
    for (arm, _seed, _noise), values in groups.items():
        means_by_arm.setdefault(arm, []).append(sum(values) / len(values))
    between = None
    if within_var is not None:
        residuals = []
        for means in means_by_arm.values():
            centre = sum(means) / len(means)
            residuals += [m - centre for m in means]
        repeats = sum(len(v) for v in groups.values()) / len(groups)
        if len(residuals) > len(means_by_arm):
            spread = sum(x * x for x in residuals) / (len(residuals) - len(means_by_arm))
            between = math.sqrt(max(0.0, spread - within_var / repeats))
    return Components(
        between=between,
        within=within,
        instances=len({(a, s, n) for a, s, n in groups}),
        seeds=len({s for _a, s, _n in groups}),
        repeats=sum(len(v) for v in groups.values()) / len(groups) if groups else 0.0,
        noise_levels=len({n for _a, _s, n in groups}),
        arms=len(means_by_arm),
        cost_per_run=cost_per_run,
    )


def paired_power(instances: int, repeats: float, within: float, effect: float, alpha: float = 0.05) -> float:
    """Power of the two-sided paired comparison to detect `effect`, by the normal approximation."""
    if within <= 0:
        return 1.0 if effect else alpha
    ncp = effect * math.sqrt(instances * repeats) / (math.sqrt(2.0) * within)
    z = NormalDist().inv_cdf(1 - alpha / 2)
    normal = NormalDist()
    return 1 - normal.cdf(z - ncp) + normal.cdf(-z - ncp)


def minimum_detectable_effect(
    components: Components, instances: int, repeats: float, alpha: float = 0.05, power: float = 0.8
) -> float | None:
    """The smallest effect the planned size detects with `power`, or None without a within-instance estimate."""
    if components.within is None:
        return None
    z_alpha = NormalDist().inv_cdf(1 - alpha / 2)
    z_power = NormalDist().inv_cdf(power)
    return (z_alpha + z_power) * math.sqrt(2.0) * components.within / math.sqrt(instances * repeats)


def plan(components: Components, effect: float, alpha: float = 0.05, target: float = 0.8) -> dict:
    """Recommended (seeds, repeats) pairs reaching the target power, plus the components they come from."""
    recommendations = []
    if components.within is not None and effect > 0:
        for seeds in range(2, 31):
            instances = seeds * components.noise_levels
            if instances < MIN_INSTANCES:
                continue
            for repeats in range(1, 11):
                p = paired_power(instances, repeats, components.within, effect, alpha)
                if p >= target:
                    runs = components.arms * instances * repeats
                    recommendations.append(
                        {
                            "seeds": seeds,
                            "repeats": repeats,
                            "instances": instances,
                            "runs": runs,
                            "power": round(p, 3),
                            "cost_usd": round(runs * components.cost_per_run, 4)
                            if components.cost_per_run is not None
                            else None,
                        }
                    )
                    break
    # Keep the trade-off: cheapest first, then only pairs with fewer repeats (which need more seeds).
    recommendations.sort(key=lambda r: (r["runs"], r["repeats"]))
    rows, fewest = [], math.inf
    for r in recommendations:
        repeats = r["repeats"]
        if isinstance(repeats, int) and repeats < fewest:
            rows.append(r)
            fewest = repeats
    rows = rows[:8]
    warning = None
    if components.seeds < MIN_SEEDS:
        warning = (
            f"the pilot has {components.seeds} seeds (< {MIN_SEEDS}): the variance estimate is unreliable; "
            f"run a pilot with at least {MIN_SEEDS} seeds x 2 repeats"
        )
    return {
        "effect": effect,
        "alpha": alpha,
        "target_power": target,
        "components": asdict(components),
        "reliable": components.seeds >= MIN_SEEDS,
        "warning": warning,
        "recommendations": rows,
        "pilot_mde": minimum_detectable_effect(
            components, components.instances, max(components.repeats, 1.0), alpha, target
        ),
    }


def pilot(ledger, experiment_id: str, metrics: list[str]) -> tuple[dict[str, list[Observation]], float | None]:
    """Metric -> observations of the experiment's latest attempt per slot, and the mean reported cost per run."""
    latest: dict[tuple, ExperimentSlot] = {}
    for slot in ledger.experiment_slots(experiment_id):
        if slot.run_id is None:
            continue
        key = (slot.arm, slot.seed, slot.noise, slot.repeat)
        if key not in latest or slot.attempt > latest[key].attempt:
            latest[key] = slot
    slots = list(latest.values())
    scores = ledger.scores_for_runs([s.run_id for s in slots], metrics)
    out: dict[str, list[Observation]] = {m: [] for m in metrics}
    for slot in slots:
        for metric in metrics:
            row = scores.get((slot.run_id, metric))
            if row and row.get("value") is not None:
                out[metric].append(
                    Observation(arm=slot.arm, seed=slot.seed, noise=slot.noise, repeat=slot.repeat, value=row["value"])
                )
    spend = ledger.experiment_spend(experiment_id)
    cost = spend.spent_usd / spend.reported_runs if spend.reported_runs else None
    return out, cost


def render(result: dict, metric: str) -> str:
    c = result["components"]

    def _f(x):
        return "-" if x is None else f"{x:.3f}"

    lines = [
        f"metric {metric}: within-instance SD {_f(c['within'])}, between-instance SD {_f(c['between'])} "
        f"({c['instances']} instances: {c['arms']} arm(s) x {c['seeds']} seeds x {c['noise_levels']} noise, "
        f"{c['repeats']:.1f} repeats)",
        f"effect {result['effect']:.3f} at alpha {result['alpha']}, target power {result['target_power']}",
    ]
    if result["recommendations"]:
        rows = [["seeds", "repeats", "instances", "runs", "power", "cost"]]
        rows += [
            [
                str(r["seeds"]),
                str(r["repeats"]),
                str(r["instances"]),
                str(r["runs"]),
                f"{r['power']:.3f}",
                "-" if r["cost_usd"] is None else f"${r['cost_usd']:.4f}",
            ]
            for r in result["recommendations"]
        ]
        widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
        lines += ["  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip() for row in rows]
    else:
        lines.append("no (seeds, repeats) pair reaches the target within 30 seeds x 10 repeats")
    mde = result["pilot_mde"]
    lines.append(f"minimum detectable effect at the pilot's size: {'unknown' if mde is None else f'{mde:.3f}'}")
    if result["warning"]:
        lines.append(f"warning: {result['warning']}")
    return "\n".join(lines)
