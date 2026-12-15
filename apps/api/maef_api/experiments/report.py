"""The statistical experiment report (phase 4.4), built only from stored data: it never runs anything.

`build_report` reads the experiment's slots, the stored scores (registry metrics at their latest version, external
metrics as posted) and the spend, pairs the arms on the task instance (see `stats`), and returns an
`ExperimentReport`: a pydantic model with no NaN or infinity anywhere (a value that cannot be a finite number is
None), so it is valid JSON. `render_markdown` turns the same model into text; it is deterministic, so only
`generated_at` differs between two renderings of the same data. The rules behind the verdicts are in
docs/STATISTICS.md.

Display rounding (Markdown only, never the JSON): numbers show 3 significant digits without an exponent
(1234.5 -> 1230, 0.123456 -> 0.123, 0.75 -> 0.75), with a Unicode minus (U+2212) for negatives.
"""

import hashlib
import json
import logging
import math
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ..artifacts import ArtifactError
from ..endings import ending_of, is_loss
from ..ledger import Ledger
from ..models import ExperimentSlot
from ..scoring import resolve_name
from ..scoring import service as scoring_service
from . import service
from . import stats as st
from .cost import price_kind, pricer
from .spec import ExperimentSpec
from .splits import HEADLINE_SPLITS, SPLIT_NAMES

TERMINAL = ("succeeded", "failed", "cancelled")
CI = 0.95
MIN_INSTANCES = 6
MINUS = chr(0x2212)  # the Unicode minus sign, for display
STATISTICS_NOTE = "fewer than 6 instances: no comparison can be significant at 95%; see docs/STATISTICS.md"
DEV_ONLY_NOTE = "dev-only: every seed is in the dev split, so these results are for tuning and make no claim"
UNFINISHED_NOTE = "report on an unfinished experiment"

Format = Literal["json", "md"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ServedValue(_Model):
    model_id: str | None
    provider: str | None
    system_fingerprint: str | None
    count: int  # turns, over the arm's runs


class ServedArm(_Model):
    values: list[ServedValue]
    consistent_runs: int
    inconsistent_runs: int
    unreported_runs: int  # settled runs in which no turn reported who served it


class ServedModelReport(_Model):
    status: Literal["recorded", "not_reported"]
    by_arm: dict[str, ServedArm]


class MetricInfo(_Model):
    version: int | None  # the registry version the values were read at; None for an external metric
    group: str | None
    unit: str | None
    higher_is_better: bool | None
    binary: bool


class ArmMetric(_Model):
    mean: float | None
    ci_low: float | None
    ci_high: float | None
    repeat_sd: float | None
    n_instances: int  # the common instances (below), kept for readers of the per-arm numbers
    n_obs: int
    n_common_instances: int  # instances where every arm has a value: all arms' stats are over these
    dropped_from_common: int  # instances some arm has but not all, left out of the per-arm stats


class IntervalOut(_Model):
    mean: float | None
    ci_low: float | None
    ci_high: float | None


class DroppedOut(_Model):
    baseline_only: int
    other_only: int
    none_values: int


class ComparisonOut(_Model):
    metric: str
    arm: str
    baseline: str
    n_pairs: int
    dropped: DroppedOut
    diff: IntervalOut
    d_z: float | None
    zero_variance: bool
    risk_difference: IntervalOut | None
    p_value: float | None
    p_adjusted: float | None
    verdict: str
    verdict_reason: str | None
    wording: str


class SplitReport(_Model):
    seeds: list[int]
    arms: dict[str, dict[str, ArmMetric]]
    comparisons: list[ComparisonOut]


class NoiseCell(_Model):
    mean: float | None
    n: int


class ArmLosses(_Model):
    infrastructure_losses: int
    abandoned: int
    agent_failures: int


class Losses(_Model):
    by_arm: dict[str, ArmLosses]
    total: ArmLosses


class Cost(_Model):
    spent_usd: float
    by_arm_usd: dict[str, float]
    ceiling_usd: float | None
    stopped_on_ceiling: bool
    unpriced_runs: int  # runs with tokens but neither a reported cost nor a price: their cost counts as 0


class StoredReport(_Model):
    digest: str
    format: str
    metric_versions: dict[str, int | None]
    created_at: str


class ExperimentReport(_Model):
    experiment_id: str
    spec_id: str
    question: str
    spec_digest: str
    git_rev: str | None
    status: str
    stop_reason: str | None
    generated_at: str
    baseline_arm: str
    arms_order: list[str]
    metrics: list[str]
    metric_versions: dict[str, int | None]
    metric_info: dict[str, MetricInfo]
    n_boot: int
    boot_seed: int
    ci: float
    # `held_out`: `arms` and `comparisons` use validation and test slots only. `dev_only`: the experiment ran dev
    # seeds only, so they are dev statistics and there is no headline verdict.
    # Absent when the spec has neither `split` nor `splits`.
    headline_scope: Literal["held_out", "dev_only"] | None = Field(default=None, exclude_if=lambda v: v is None)
    arms: dict[str, dict[str, ArmMetric]]
    comparisons: list[ComparisonOut]
    by_split: dict[str, SplitReport] | None
    by_noise: dict[str, dict[str, dict[str, NoiseCell]]]
    losses: Losses
    cost: Cost
    served_model: ServedModelReport
    warnings: list[str]


def _f(x: float | None) -> float | None:
    """A finite float or None: nothing that is not valid JSON leaves this module. Rounded to 12 significant
    digits, because bootstrap arithmetic differs in the last bit between Python versions (3.11 vs 3.12), and a
    report must not change just because it was generated by another interpreter."""
    return float(f"{x:.12g}") if x is not None and math.isfinite(x) else None


def _interval(i: st.Interval | None) -> IntervalOut | None:
    return None if i is None else IntervalOut(mean=_f(i.mean), ci_low=_f(i.ci_low), ci_high=_f(i.ci_high))


def _comparison(c: st.Comparison) -> ComparisonOut:
    diff = IntervalOut(mean=_f(c.diff.mean), ci_low=_f(c.diff.ci_low), ci_high=_f(c.diff.ci_high))
    return ComparisonOut(
        metric=c.metric,
        arm=c.other,
        baseline=c.baseline,
        n_pairs=c.n_pairs,
        dropped=DroppedOut(**asdict(c.dropped)),
        diff=diff,
        d_z=_f(c.d_z),
        zero_variance=c.zero_variance,
        risk_difference=_interval(c.risk_difference),
        p_value=_f(c.p_value),
        p_adjusted=_f(c.p_adjusted),
        verdict=c.verdict,
        verdict_reason=c.verdict_reason,
        wording=c.wording,
    )


def _arm_metric(a: st.ArmStats, dropped: int) -> ArmMetric:
    return ArmMetric(
        mean=_f(a.mean),
        ci_low=_f(a.ci_low),
        ci_high=_f(a.ci_high),
        repeat_sd=_f(a.repeat_sd),
        n_instances=a.n_instances,
        n_obs=a.n_obs,
        n_common_instances=a.n_instances,
        dropped_from_common=dropped,
    )


def _family(
    obs_by_metric: dict[str, list[st.Observation]],
    arms: list[str],
    info: dict[str, tuple[bool | None, bool]],
    *,
    n_boot: int,
    seed: int,
) -> tuple[dict[str, dict[str, ArmMetric]], list[ComparisonOut]]:
    """Per-arm stats and the comparisons of one Holm family. Per-arm stats are over the common instances (every arm
    has a value), from one shared seeded bootstrap, so they do not depend on arm order; comparisons stay pairwise."""
    report = st.compare_all(obs_by_metric, arms, info, n_boot=n_boot, seed=seed, ci=CI)
    table: dict[str, dict[str, ArmMetric]] = {a: {} for a in arms}
    for metric, obs in obs_by_metric.items():
        # one seed for the metric's family that does not depend on the order of the non-baseline arms; for two
        # arms it is the comparison's own seed, so the numbers equal the comparison's
        family_seed = st.derive_seed(seed, metric, ",".join(sorted(arms[1:])))
        stats, dropped = st.common_arm_stats(obs, arms, n_boot=n_boot, seed=family_seed, ci=CI)
        for arm in arms:
            table[arm][metric] = _arm_metric(stats[arm], dropped)
    return table, [_comparison(c) for c in report.comparisons]


def _latest(slots: list[ExperimentSlot]) -> list[ExperimentSlot]:
    latest: dict[tuple, ExperimentSlot] = {}
    for s in slots:
        k = (s.arm, s.seed, s.noise, s.repeat)
        if k not in latest or s.attempt > latest[k].attempt:
            latest[k] = s
    return list(latest.values())


def build_report(
    ledger: Ledger,
    artifacts,
    experiment_id: str,
    *,
    runs=None,
    n_boot: int = 10_000,
    boot_seed: int | None = None,
    generated_at: str | None = None,
) -> ExperimentReport:
    """The report of an experiment from stored data only. `runs` (optional) lets scoring and the cost use the
    arms' model profiles; without it a run missing a score is scored without a price, and spend counts only
    reported costs. Raises `service.ExperimentError` (404) for an unknown experiment.

    Scores the finished runs that lack a stored score at the latest metric versions first (the same lazy
    writing the API's GET does), guarded: a scoring failure leaves those values missing instead of failing."""
    record = service.get(ledger, experiment_id)
    spec = ExperimentSpec.model_validate(yaml.safe_load(service.spec_text(ledger, experiment_id)))
    profiles = service._profiles_or_none(ledger, runs, experiment_id) if runs is not None else None
    facts = ledger.experiment_run_facts(experiment_id)
    arms = list(spec.arms)
    metrics = list(spec.metrics)
    defs = {m: d for m in metrics if (d := resolve_name(m)) is not None}
    seed = record.shuffle_seed if boot_seed is None else boot_seed

    counted = [
        row["run_id"] for row in facts if row["status"] in TERMINAL and not is_loss(ending_of(row["terminal_reason"]))
    ]
    pricing = scoring_service.Pricing(runs, {experiment_id: profiles} if profiles is not None else {})
    try:
        scoring_service.ensure_scored(ledger, artifacts, pricing, counted, [d.name for d in defs.values()])
    except Exception as exc:  # noqa: BLE001  # report from whatever rows exist
        logging.getLogger("maef.scoring").warning("scoring for the report failed: %s", type(exc).__name__)
    stored = ledger.scores_for_runs(counted, sorted({d.name for d in defs.values()}))
    external = {(s["run_id"], s["metric"]): s["value"] for s in ledger.experiment_scores(experiment_id)}

    # Observations: the latest attempt of each slot, when its run ended as the agent's own outcome.
    slots = ledger.experiment_slots(experiment_id)
    obs: dict[str, list[st.Observation]] = {m: [] for m in metrics}
    for s in _latest(slots):
        if s.state == "abandoned" or s.run_id is None or s.run_status not in TERMINAL or s.ending != "agent":
            continue
        for metric in metrics:
            if metric in defs:
                row = stored.get((s.run_id, defs[metric].name))
                value = row["value"] if row is not None and row["version"] == defs[metric].version else None
            else:
                value = external.get((s.run_id, metric))
            obs[metric].append(st.Observation(s.arm, s.seed, s.noise, s.repeat, _f(value)))

    info = {m: ((defs[m].higher_is_better, defs[m].unit == "1/0") if m in defs else (None, False)) for m in metrics}
    split_by_seed = {s.seed: (s.split or spec.split_of(s.seed)) for s in slots}
    headline_scope: Literal["held_out", "dev_only"] | None = None
    headline_obs = obs
    if spec.uses_splits:
        headline_obs = {m: [o for o in xs if split_by_seed.get(o.seed) in HEADLINE_SPLITS] for m, xs in obs.items()}
        held_out = any(s in HEADLINE_SPLITS for s in split_by_seed.values())
        headline_scope = "held_out" if held_out else "dev_only"
        if not held_out:
            headline_obs = obs  # dev statistics, labelled as such: there is no headline
    arm_table, comparisons = _family(headline_obs, arms, info, n_boot=n_boot, seed=seed)

    by_split: dict[str, SplitReport] | None = None
    if spec.uses_splits:
        by_split = {}
        for name in SPLIT_NAMES:
            seeds = sorted(sd for sd, sp in split_by_seed.items() if sp == name)
            if not seeds:
                continue
            part = {m: [o for o in xs if o.seed in set(seeds)] for m, xs in obs.items()}
            table, comps = _family(part, arms, info, n_boot=n_boot, seed=seed)
            by_split[name] = SplitReport(seeds=seeds, arms=table, comparisons=comps)

    by_noise: dict[str, dict[str, dict[str, NoiseCell]]] = {}
    for metric in metrics:
        if metric not in defs or defs[metric].group != "outcome":
            continue
        levels = sorted({o.noise for o in obs[metric]})
        by_noise[metric] = {}
        for level in levels:
            cells = {}
            for arm in arms:
                vals = [
                    float(o.value) for o in obs[metric] if o.arm == arm and o.noise == level and o.value is not None
                ]
                cells[arm] = NoiseCell(mean=_f(math.fsum(vals) / len(vals)) if vals else None, n=len(vals))
            by_noise[metric][str(level)] = cells

    losses = _losses(arms, slots, facts)
    cost = _cost(arms, facts, record.ceiling_usd, record.status, record.stop_reason, profiles)

    warnings: list[str] = []
    if headline_scope == "dev_only":
        warnings.append(DEV_ONLY_NOTE)
    if record.status != "finished":
        warnings.append(UNFINISHED_NOTE)
    if any(c.n_pairs < MIN_INSTANCES for c in comparisons):
        warnings.append(STATISTICS_NOTE)
    for name, part in (by_split or {}).items():
        if any(c.n_pairs < MIN_INSTANCES for c in part.comparisons):
            warnings.append(f"split {name}: {STATISTICS_NOTE}")
    for label, tbl in [("", arm_table), *[(f"split {n}: ", p.arms) for n, p in (by_split or {}).items()]]:
        for metric in metrics:
            k = tbl[arms[0]][metric].dropped_from_common
            if k:
                warnings.append(
                    f"{label}{metric}: {k} instance(s) dropped from the per-arm stats because some arm lacked them"
                )
    for metric in metrics:
        if not any(o.value is not None for o in obs[metric]):
            warnings.append(f"no data for metric {metric}")
    if cost.unpriced_runs:
        warnings.append(f"{cost.unpriced_runs} runs have no reported cost and no known price: counted as $0")

    served_model = _served_model(arms, facts)
    warnings += _served_warnings(served_model)

    return ExperimentReport(
        experiment_id=record.id,
        spec_id=record.spec_id,
        question=record.question,
        spec_digest=record.spec_digest,
        git_rev=record.git_rev,
        status=record.status,
        stop_reason=record.stop_reason,
        generated_at=generated_at or datetime.now(UTC).isoformat(timespec="seconds"),
        baseline_arm=arms[0],
        arms_order=arms,
        metrics=metrics,
        metric_versions={m: (defs[m].version if m in defs else None) for m in metrics},
        metric_info={
            m: MetricInfo(
                version=defs[m].version if m in defs else None,
                group=defs[m].group if m in defs else None,
                unit=defs[m].unit if m in defs else None,
                higher_is_better=info[m][0],
                binary=info[m][1],
            )
            for m in metrics
        },
        n_boot=n_boot,
        boot_seed=seed,
        ci=CI,
        headline_scope=headline_scope,
        arms=arm_table,
        comparisons=comparisons,
        by_split=by_split,
        by_noise=by_noise,
        losses=losses,
        cost=cost,
        served_model=served_model,
        warnings=warnings,
    )


def _served_model(arms: list[str], facts: list[dict]) -> ServedModelReport:
    """Per arm, the distinct served tuples (summed over runs) and how many settled runs were consistent,
    inconsistent or reported nothing."""
    by_arm: dict[str, ServedArm] = {}
    for arm in arms:
        totals: dict[tuple, int] = {}
        counts = {"consistent": 0, "inconsistent": 0, "unreported": 0}
        for row in facts:
            if row["arm"] != arm or row["status"] not in TERMINAL:
                continue
            flag = row.get("served_consistent")
            counts["unreported" if flag is None else "consistent" if flag else "inconsistent"] += 1
            for v in row.get("served_values") or []:
                key = (v.get("model_id"), v.get("provider"), v.get("system_fingerprint"))
                totals[key] = totals.get(key, 0) + int(v["count"])
        ordered = sorted(totals.items(), key=lambda kv: (-kv[1], tuple(x or "" for x in kv[0])))
        by_arm[arm] = ServedArm(
            values=[ServedValue(model_id=k[0], provider=k[1], system_fingerprint=k[2], count=n) for k, n in ordered],
            consistent_runs=counts["consistent"],
            inconsistent_runs=counts["inconsistent"],
            unreported_runs=counts["unreported"],
        )
    reported = any(a.consistent_runs or a.inconsistent_runs for a in by_arm.values())
    return ServedModelReport(status="recorded" if reported else "not_reported", by_arm=by_arm)


def _served_warnings(served: ServedModelReport) -> list[str]:
    out: list[str] = []
    for arm, a in served.by_arm.items():
        if a.inconsistent_runs:
            out.append(
                f"arm {arm}: {a.inconsistent_runs} run(s) were served inconsistently between turns; see served_model"
            )
        for label, field in (("models", "model_id"), ("providers", "provider")):
            n = len({getattr(v, field) for v in a.values if getattr(v, field) is not None})
            if n > 1:
                out.append(f"arm {arm} was served by {n} different {label}; see served_model")
    return out


def _served_summary_line(served: ServedModelReport) -> str:
    if served.status == "not_reported":
        return "not reported"
    bad = [arm for arm, a in served.by_arm.items() if a.inconsistent_runs]
    return f"inconsistent in arm {', '.join(bad)}" if bad else "consistent"


def _losses(arms: list[str], slots: list[ExperimentSlot], facts: list[dict]) -> Losses:
    by_arm = {a: [0, 0, 0] for a in arms}  # infrastructure losses (attempts), abandoned slots, agent failures
    for row in facts:
        if row["arm"] in by_arm and row["status"] in TERMINAL and is_loss(ending_of(row["terminal_reason"])):
            by_arm[row["arm"]][0] += 1
    for s in _latest(slots):
        if s.arm not in by_arm:
            continue
        if s.state == "abandoned":
            by_arm[s.arm][1] += 1
        elif s.run_status == "failed" and s.ending == "agent":
            by_arm[s.arm][2] += 1
    rows = {a: ArmLosses(infrastructure_losses=v[0], abandoned=v[1], agent_failures=v[2]) for a, v in by_arm.items()}
    total = ArmLosses(
        infrastructure_losses=sum(v[0] for v in by_arm.values()),
        abandoned=sum(v[1] for v in by_arm.values()),
        agent_failures=sum(v[2] for v in by_arm.values()),
    )
    return Losses(by_arm=rows, total=total)


def _cost(arms, facts, ceiling, status, stop_reason, profiles) -> Cost:
    price = pricer(profiles or {})
    by_arm = dict.fromkeys(arms, 0.0)
    unpriced = 0
    for row in facts:
        arm = row["arm"]
        if row["reported_cost"] is not None:
            by_arm[arm] = by_arm.get(arm, 0.0) + float(row["reported_cost"])
            continue
        tokens = row["tokens"]
        profile = (profiles or {}).get(arm)
        if profile is None or price_kind(profile) == "unknown":
            unpriced += 1 if any(tokens.values()) else 0
        by_arm[arm] = by_arm.get(arm, 0.0) + price(arm, tokens)
    return Cost(
        spent_usd=math.fsum(by_arm.values()),
        by_arm_usd=by_arm,
        ceiling_usd=ceiling,
        stopped_on_ceiling=status == "stopped" and stop_reason == "ceiling",
        unpriced_runs=unpriced,
    )


def content_digest(report: ExperimentReport) -> str:
    """sha256 of the report's canonical JSON without `generated_at`: equal for a rebuild of unchanged data."""
    data = report.model_dump(mode="json")
    data.pop("generated_at")
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def store_report(ledger: Ledger, artifacts, report: ExperimentReport) -> dict[str, tuple[str, str]]:
    """Store the JSON and the Markdown of `report` (content-addressed) and record both, unless the newest stored
    report of that format has the same content ignoring `generated_at`: then nothing is written and the STORED
    copy is returned, so polling does not fill the store and its digest stays stable (its `generated_at` is the
    time it was first built). -> {format: (digest, text)} of what is now the latest stored copy."""
    content = content_digest(report)
    out = {}
    for fmt, text, mime in (
        ("json", to_json(report), "application/json"),
        ("md", render_markdown(report), "text/markdown"),
    ):
        last = ledger.latest_experiment_report(report.experiment_id, fmt)
        if last is not None and last["content_digest"] == content:
            try:
                out[fmt] = (last["digest"], artifacts.read(last["digest"]).decode("utf-8"))
                continue
            except ArtifactError:
                pass  # the stored bytes are gone: store this one again
        ref = artifacts.put(text.encode("utf-8"), name=f"{report.experiment_id}-report.{fmt}", mime=mime)
        ledger.record_experiment_report(report.experiment_id, ref.digest, fmt, report.metric_versions, content)
        out[fmt] = (ref.digest, text)
    return out


# --- rendering ---


def to_json(report: ExperimentReport) -> str:
    """The report as JSON text: a stable key order, 2-space indent, trailing newline, no NaN or infinity."""
    return json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _num(x: float | None) -> str:
    if x is None:
        return "n/a"
    if x == 0:
        return "0"
    text = format(Decimal(f"{x:.3g}"), "f")
    return text.replace("-", MINUS)


def _signed(x: float | None) -> str:
    if x is None:
        return "n/a"
    text = _num(x)
    return text if text.startswith(MINUS) or text == "0" else "+" + text


def _cell(a: ArmMetric) -> str:
    if a.mean is None:
        return "n/a"
    ci = f" [{_num(a.ci_low)}, {_num(a.ci_high)}]" if a.ci_low is not None else ""
    sd = f", sd {_num(a.repeat_sd)}" if a.repeat_sd is not None else ""
    return f"{_num(a.mean)}{ci}{sd}"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join(" --- " for _ in header) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out


def _label(report: ExperimentReport, metric: str) -> str:
    v = report.metric_versions.get(metric)
    return f"{metric}@{v}" if v is not None else metric


def _arm_section(report: ExperimentReport, table: dict[str, dict[str, ArmMetric]]) -> list[str]:
    arms = report.arms_order
    header = ["metric"] + [a + (" (baseline)" if a == report.baseline_arm else "") for a in arms]
    rows = [[_label(report, m)] + [_cell(table[a][m]) for a in arms] for m in report.metrics]
    return _table(header, rows)


def _comparison_section(report: ExperimentReport, comps: list[ComparisonOut], *, verdicts: bool = True) -> list[str]:
    rows = []
    for c in comps:
        d = c.diff
        diff = (
            "n/a"
            if d.mean is None
            else f"{_signed(d.mean)}"
            + (f" [{_signed(d.ci_low)}, {_signed(d.ci_high)}]" if d.ci_low is not None else "")
        )
        shown = c.verdict if verdicts else "-"
        rows.append(
            [_label(report, c.metric), f"{c.arm} vs {c.baseline}", diff, _num(c.d_z), _num(c.p_adjusted), shown]
        )
    out = _table(["metric", "comparison", f"diff [{report.ci * 100:g}% CI]", "d_z", "p_adj", "verdict"], rows)
    if verdicts:
        out.append("")
        out += [f"- {c.wording}" for c in comps]
    return out


def render_markdown(report: ExperimentReport) -> str:
    r = report
    lines = [f"# {r.question}", ""]
    if r.warnings:
        lines += ["> **Warnings**", ">"] + [f"> - {w}" for w in r.warnings] + [""]
    versions = ", ".join(_label(r, m) for m in r.metrics)
    stop = f" ({r.stop_reason})" if r.stop_reason else ""
    lines += _table(
        ["", ""],
        [
            ["Experiment", f"{r.experiment_id} (spec {r.spec_id})"],
            ["Spec digest", r.spec_digest[:12]],
            ["Git rev", (r.git_rev or "unknown")[:12]],
            ["Status", f"{r.status}{stop}"],
            ["Baseline arm", r.baseline_arm],
            ["Arms", ", ".join(r.arms_order)],
            ["Metrics", versions],
            ["Bootstrap", f"{r.n_boot} resamples, seed {r.boot_seed}, {r.ci * 100:g}% intervals"],
            ["Served model", _served_summary_line(r.served_model)],
            ["Generated", r.generated_at],
        ],
    )
    lines += [
        "",
        f"Cells show mean [{r.ci * 100:g}% CI] over task instances (repeats averaged), then the SD between repeats.",
        "",
    ]
    dev_only = r.headline_scope == "dev_only"
    scope = {"held_out": " (validation and test only)", "dev_only": " (dev only: no headline verdict)"}
    lines += [f"## Arms{scope.get(r.headline_scope or '', '')}", "", *_arm_section(r, r.arms)]
    if dev_only:
        lines += ["", "## Dev comparisons against the baseline (descriptive: results are dev-only, no verdict)", ""]
        lines += _comparison_section(r, r.comparisons, verdicts=False)
    else:
        lines += ["", "## Comparisons against the baseline", "", *_comparison_section(r, r.comparisons)]
    if r.by_split:
        lines += ["", "## By split", ""]
        for name, part in r.by_split.items():
            lines += [f"### {name} (seeds {', '.join(map(str, part.seeds))})", ""]
            lines += [*_arm_section(r, part.arms), "", *_comparison_section(r, part.comparisons), ""]
        lines.pop()
    if r.by_noise:
        lines += ["", "## By noise level (descriptive, no tests)", ""]
        rows = []
        for metric, levels in r.by_noise.items():
            for level, cells in levels.items():
                rows.append(
                    [_label(r, metric), level] + [f"{_num(cells[a].mean)} (n={cells[a].n})" for a in r.arms_order]
                )
        lines += _table(["metric", "noise", *r.arms_order], rows)
    lines += ["", "## Losses", ""]
    loss_rows = [
        [a, str(v.infrastructure_losses), str(v.abandoned), str(v.agent_failures)] for a, v in r.losses.by_arm.items()
    ]
    t = r.losses.total
    loss_rows.append(["total", str(t.infrastructure_losses), str(t.abandoned), str(t.agent_failures)])
    lines += _table(["arm", "infrastructure losses", "abandoned", "agent failures"], loss_rows)
    lines += ["", "## Cost", ""]
    cost_rows = [[a, f"${r.cost.by_arm_usd.get(a, 0.0):.4f}"] for a in r.arms_order]
    cost_rows.append(["total", f"${r.cost.spent_usd:.4f}"])
    lines += _table(["arm", "spent"], cost_rows)
    ceiling = "no ceiling" if r.cost.ceiling_usd is None else f"ceiling ${r.cost.ceiling_usd:.2f}"
    lines += ["", f"{ceiling}; stopped on the ceiling: {'yes' if r.cost.stopped_on_ceiling else 'no'}.", ""]
    return "\n".join(lines)
