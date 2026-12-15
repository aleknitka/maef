"""The regression gate (6.3, maef#471): is a candidate agent revision at least as good as the released one?

`maef agent gate` runs a 2-arm experiment (arms `released` and `candidate`: the same agent pinned to two git
revisions) on the held-out `validation` split and applies a non-inferiority rule. Nothing here calls a model.

The rule, per gated metric:
- the paired difference candidate - released, oriented so positive means better (the metric registry says which
  direction is better; a lower-is-better metric is negated);
- its confidence interval is the existing paired-by-instance percentile bootstrap (`experiments.stats.compare`,
  repeats averaged within an instance, 10 000 resamples), at 95% for every metric. No multiple-comparison
  correction: the gate passes only when every metric passes (an intersection-union test), so testing each metric at
  5% already keeps the chance of passing a regression under 5%. A correction would only widen the intervals and
  refuse good candidates more often;
- PASS when the interval's lower bound is above -margin. FAIL otherwise. A metric with fewer than two comparable
  instances is INSUFFICIENT: the gate has no verdict (exit 2), it never passes silently.

Margins: `hidden_pass_rate` 0.05 absolute; `cost_usd` and `tokens_total` 10% of the released arm's mean (relative).
`--margin METRIC=VALUE` (a trailing % means relative) overrides one, `--metric` gates one more.

Interface: `parse_margin`, `build_margins`, `released_revision`, `GateTarget`, `render_spec`, `evaluate`,
`evaluate_ledger`, `GateResult`, `GateError`. Exit codes: `EXIT_PASS` 0, `EXIT_FAIL` 1, `EXIT_NO_VERDICT` 2.
"""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import experiment_new as en
from .experiments import spec as spec_mod
from .experiments import stats as st
from .experiments.results import metric_column
from .gitrepo import GitError, GitRepo, run_git
from .scoring import resolve_name

EXIT_PASS, EXIT_FAIL, EXIT_NO_VERDICT = 0, 1, 2
ALPHA = 0.05
N_BOOT = 10_000
RELEASED, CANDIDATE = "released", "candidate"
GATE_SPLIT = "validation"


class GateError(Exception):
    """A usage or data problem that stops the gate from giving a verdict; the message says what to do."""


@dataclass(frozen=True)
class Margin:
    value: float
    relative: bool = False

    def text(self) -> str:
        return f"{self.value * 100:g}% of the released mean" if self.relative else f"{self.value:g}"

    def short(self) -> str:
        return f"{self.value * 100:g}%" if self.relative else f"{self.value:g}"


DEFAULT_MARGINS: dict[str, Margin] = {
    "hidden_pass_rate": Margin(0.05),
    "cost_usd": Margin(0.10, relative=True),
    "tokens_total": Margin(0.10, relative=True),
}
# Used for a metric added with `--metric` and given no `--margin`: a tenth of the released mean.
FALLBACK_MARGIN = Margin(0.10, relative=True)


def parse_margin(text: str) -> tuple[str, Margin]:
    """`METRIC=VALUE` -> (metric, Margin); a value ending in % is relative (`cost_usd=15%` is 15% of the released
    mean), anything else absolute (`hidden_pass_rate=0.02`)."""
    metric, sep, raw = text.partition("=")
    metric, raw = metric.strip(), raw.strip()
    if not sep or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", metric) or not raw:
        raise GateError(f"--margin {text!r}: expected METRIC=VALUE, for example hidden_pass_rate=0.02 or cost_usd=15%")
    relative = raw.endswith("%")
    try:
        value = float(raw[:-1] if relative else raw)
    except ValueError:
        raise GateError(
            f"--margin {text!r}: {raw!r} is not a number (use 0.02, or 15% for a relative margin)"
        ) from None
    if relative:
        value /= 100.0
    if not math.isfinite(value) or value < 0:
        raise GateError(f"--margin {text!r}: the margin must be zero or more")
    return metric, Margin(value, relative)


def build_margins(overrides: list[str] | None = None, extra_metrics: list[str] | None = None) -> dict[str, Margin]:
    """The gated metrics with their margins: the defaults, `--metric` additions, then `--margin` overrides. A
    `--margin` for a metric that is not gated adds it (naming a margin is asking for the check)."""
    margins = dict(DEFAULT_MARGINS)
    for name in extra_metrics or []:
        margins.setdefault(name, FALLBACK_MARGIN)
    for text in overrides or []:
        name, margin = parse_margin(text)
        margins[name] = margin
    for name in margins:
        definition = resolve_name(name)
        if definition is None:
            raise GateError(f"metric {name!r} is not in the metric registry, so it has no direction to gate on")
        if definition.higher_is_better is None:
            raise GateError(
                f"metric {name!r} has no better direction (neither higher nor lower), so it cannot be gated"
            )
    return margins


# --- the two revisions ---


def _tags(root: Path, agent: str) -> list[int]:
    from .release import _tags as tags

    return tags(root, agent)


def released_revision(root: Path, agent: str, released: str | None = None) -> tuple[str, str]:
    """(commit sha, how it was named) of the released revision. `released` is a git revision (sha, branch, tag) or
    `vN` for release N of the agent; omitted, it is the newest release: the highest tag `agent/<name>/vN`, else the
    commit that introduced the newest release notes (merged but not yet tagged)."""
    repo = GitRepo(root)
    try:
        if released:
            if re.fullmatch(r"v\d+", released):
                return repo.resolve_revision(f"agent/{agent}/{released}"), f"{agent} {released}"
            return repo.resolve_revision(released), released
        tags = _tags(root, agent)
        if tags:
            return repo.resolve_revision(f"agent/{agent}/v{tags[-1]}"), f"{agent} v{tags[-1]}"
        from .release import _notes

        notes = _notes(root, agent)
        if notes:
            version = max(notes)
            rel = notes[version].relative_to(root).as_posix()
            found = (
                run_git(root, "log", "--diff-filter=A", "--format=%H", "-n", "1", "HEAD", "--", rel).decode().split()
            )
            if found:
                return found[0], f"{agent} v{version} (merged, untagged)"
    except GitError as exc:
        raise GateError(f"cannot resolve the released revision: {exc}") from None
    raise GateError(f"{agent} has no release yet: there is nothing to compare a candidate with (promote it first)")


def candidate_revision(root: Path, candidate: str) -> str:
    try:
        return GitRepo(root).resolve_revision(candidate)
    except GitError as exc:
        raise GateError(f"cannot resolve --candidate {candidate!r}: {exc}") from None


@dataclass(frozen=True)
class GateTarget:
    """What the candidate arm runs: an agent reference (`agent` or `agent@variant`) at a revision, with an
    optional inline overlay (a promoted experiment arm's `overrides`)."""

    agent_ref: str
    revision: str
    overrides: dict[str, Any] | None = None


def gate_id(agent: str, released: str, candidate: str) -> str:
    return f"gate-{en._slug(agent, 30)}-{candidate[:7]}-{released[:7]}"[:62].strip("-")


def render_spec(
    spec_id: str,
    agent: str,
    released_rev: str,
    candidate: GateTarget,
    *,
    family: str,
    size: str,
    metrics: list[str],
    budget: dict[str, int],
) -> str:
    seeds, repeats = en.SIZES[size]
    question = f"Is {agent} at {candidate.revision[:12]} at least as good as the release at {released_rev[:12]}?"
    lines = [
        f"# {spec_id}: written by `maef agent gate`; the candidate must not be worse than the release by more than",
        "# the margin on the validation split. Arms are the same agent at two git revisions.",
        "schema_version: maef.dev/v1alpha1",
        f"id: {spec_id}",
        f"question: {en._flow(question)}",
        "arms:",
        f"  {RELEASED}:  # the current release",
        f"    agent: {agent}",
        f"    revision: {released_rev}",
        f"  {CANDIDATE}:  # the revision under test",
        f"    agent: {candidate.agent_ref}",
        f"    revision: {candidate.revision}",
    ]
    if candidate.overrides is not None:
        lines.append(f"    overrides: {en._flow(candidate.overrides)}")
    lines += [
        "# Revisions differ in anything, so no factor is declared fixed.",
        "fixed: []",
        "task:",
        f"  family: {family}",
        "  noise_levels: [0]",
        f"  seeds: {{start: 1, count: {seeds}}}  # {seeds} validation seeds",
        f"split: {GATE_SPLIT}  # held out from tuning; never the test split",
        f"repeats: {repeats}",
        f"metrics: [{', '.join(metrics)}]",
        f"budget_per_run: {en._flow(budget)}",
        "",
    ]
    return "\n".join(lines)


# --- evaluation ---


@dataclass(frozen=True)
class MetricGate:
    metric: str
    direction: str  # "higher" or "lower": which way is better
    status: str  # pass | fail | insufficient
    n_pairs: int
    released_mean: float | None
    candidate_mean: float | None
    diff: float | None  # candidate - released, oriented: positive = better
    ci_low: float | None
    ci_high: float | None
    margin: Margin
    allowed: float | None  # the margin in the metric's own unit (relative: margin x released mean)
    shortfall: float | None  # how far the lower bound is below -allowed (only for a fail)

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "direction": self.direction,
            "status": self.status,
            "n_pairs": self.n_pairs,
            "released_mean": self.released_mean,
            "candidate_mean": self.candidate_mean,
            "diff": self.diff,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "margin": {"value": self.margin.value, "relative": self.margin.relative, "text": self.margin.text()},
            "allowed": self.allowed,
            "shortfall": self.shortfall,
        }


def _n(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.4g}"


@dataclass(frozen=True)
class GateResult:
    experiment_id: str
    agent: str
    released_revision: str | None
    candidate_revision: str | None
    ci: float
    n_boot: int
    metrics: list[MetricGate]
    notes: list[str] = field(default_factory=list)
    spec: spec_mod.ExperimentSpec | None = field(default=None, repr=False, compare=False)

    @property
    def verdict(self) -> str:
        if any(m.status == "fail" for m in self.metrics):
            return "fail"
        if any(m.status == "insufficient" for m in self.metrics):
            return "insufficient_data"
        return "pass"

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"

    @property
    def exit_code(self) -> int:
        return {"pass": EXIT_PASS, "fail": EXIT_FAIL}.get(self.verdict, EXIT_NO_VERDICT)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "agent": self.agent,
            "released_revision": self.released_revision,
            "candidate_revision": self.candidate_revision,
            "verdict": self.verdict,
            "passed": self.passed,
            "exit_code": self.exit_code,
            "ci": self.ci,
            "n_boot": self.n_boot,
            "metrics": [m.to_dict() for m in self.metrics],
            "notes": self.notes,
            "failing": [m.metric for m in self.metrics if m.status == "fail"],
            "insufficient": [m.metric for m in self.metrics if m.status == "insufficient"],
        }

    def summary(self) -> str:
        """One line for release notes and audit: `pass (hidden_pass_rate, cost_usd, tokens_total)`."""
        return f"{self.verdict} ({', '.join(m.metric for m in self.metrics)}) in {self.experiment_id}"

    def lines(self) -> list[str]:
        head = f"regression gate for {self.agent}: candidate {(self.candidate_revision or '?')[:12]} vs released "
        out = [
            head + f"{(self.released_revision or '?')[:12]} (experiment {self.experiment_id}, split {GATE_SPLIT})",
            f"{self.ci * 100:g}% intervals for each of {len(self.metrics)} metrics (all must pass), paired bootstrap; "
            "diff is candidate minus released, positive = better",
            "",
        ]
        rows = [("metric", "diff", f"{self.ci * 100:g}% CI", "margin", "result")]
        for m in self.metrics:
            ci = "n/a" if m.ci_low is None or m.ci_high is None else f"[{m.ci_low:+.4g}, {m.ci_high:+.4g}]"
            margin = m.margin.short() if m.allowed is None else f"-{m.allowed:.4g} ({m.margin.short()})"
            rows.append((m.metric, _n(m.diff), ci, margin, {"pass": "PASS", "fail": "FAIL"}.get(m.status, "NO DATA")))
        widths = [max(len(r[i]) for r in rows) for i in range(5)]
        for r in rows:
            out.append("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())
        out.append("")
        for m in self.metrics:
            if m.status == "fail":
                out.append(
                    f"FAIL {m.metric}: the candidate is {abs(m.diff or 0):.4g} "
                    f"{'worse' if (m.diff or 0) < 0 else 'better'} on average and the interval's lower bound is "
                    f"{m.ci_low:+.4g}, {m.shortfall:.4g} below the allowed -{m.allowed:.4g} ({m.margin.text()})"
                )
            elif m.status == "insufficient":
                out.append(
                    f"NO DATA {m.metric}: {m.n_pairs} comparable instance(s), at least 2 are needed; "
                    "raise the seeds or repeats (a bigger --size) and run the gate again"
                )
        out += [f"note: {n}" for n in self.notes]
        if self.verdict == "pass":
            out.append("PASS: the candidate is within the margin of the release on every gated metric")
        elif self.verdict == "fail":
            out.append(
                f"FAIL: {', '.join(m.metric for m in self.metrics if m.status == 'fail')} regressed beyond the margin"
            )
        else:
            out.append(
                "NO VERDICT: not enough data for "
                + ", ".join(m.metric for m in self.metrics if m.status == "insufficient")
            )
        return out


def ci_level(n_metrics: int) -> float:
    """The interval level for each metric. It does not depend on how many metrics are gated: every metric must
    pass, so each at 5% keeps the gate's chance of passing a regression under 5% (an intersection-union test)."""
    del n_metrics
    return 1.0 - ALPHA


def evaluate(
    spec: spec_mod.ExperimentSpec,
    table: Mapping[str, Any],
    margins: Mapping[str, Margin],
    *,
    experiment_id: str,
    status: str,
    n_boot: int = N_BOOT,
) -> GateResult:
    """Apply the non-inferiority rule to a finished gate experiment (its spec, and its `maef experiment results`
    table: the runs the report's statistics count, with their metric values). Raises GateError when the experiment
    is not a gate experiment or is not finished."""
    if set(spec.arms) != {RELEASED, CANDIDATE}:
        raise GateError(
            f"{experiment_id} is not a gate experiment: its arms are {', '.join(spec.arms)}, not "
            f"{RELEASED} and {CANDIDATE}"
        )
    selected = spec.selected_splits()
    if selected != (GATE_SPLIT,):
        raise GateError(
            f"{experiment_id} does not use only the {GATE_SPLIT} split ({selected}); a gate never "
            "trains on dev seeds or spends the test split"
        )
    if status != "finished":
        raise GateError(
            f"experiment {experiment_id} is {status}, not finished: let it finish "
            f"(`maef experiment run --resume {experiment_id}`) and evaluate it again"
        )
    rows = [r for r in table["rows"] if r.get("counted")]
    other = {r["split"] for r in rows} - {GATE_SPLIT}
    if other:
        raise GateError(f"{experiment_id} has runs outside the {GATE_SPLIT} split ({', '.join(sorted(other))})")
    ci = ci_level(len(margins))
    metrics: list[MetricGate] = []
    for name, margin in margins.items():
        if name not in spec.metrics:
            raise GateError(f"{experiment_id} did not measure {name}: its metrics are {', '.join(spec.metrics)}")
        definition = resolve_name(name)
        if definition is None or definition.higher_is_better is None:
            raise GateError(f"metric {name!r} has no direction to gate on")
        column = metric_column(name)
        obs = [
            st.Observation(r["arm"], int(r["seed"]), int(r["noise"]), int(r["repeat"]), r.get(column))
            for r in rows
            if r["arm"] in (RELEASED, CANDIDATE)
        ]
        comparison = st.compare(
            obs,
            RELEASED,
            CANDIDATE,
            metric=name,
            higher_is_better=definition.higher_is_better,
            binary=definition.unit == "1/0",
            n_boot=n_boot,
            seed=st.derive_seed(0, name, CANDIDATE),
            ci=ci,
        )
        metrics.append(_metric_gate(name, definition.higher_is_better, margin, comparison))
    return GateResult(
        experiment_id=experiment_id,
        agent=spec.arms[RELEASED].agent,
        released_revision=spec.arms[RELEASED].revision,
        candidate_revision=spec.arms[CANDIDATE].revision,
        ci=ci,
        n_boot=n_boot,
        metrics=metrics,
        spec=spec,
    )


def _metric_gate(name: str, higher_is_better: bool, margin: Margin, c: st.Comparison) -> MetricGate:
    sign = 1.0 if higher_is_better else -1.0
    released = c.arms[RELEASED].mean
    candidate = c.arms[CANDIDATE].mean
    direction = "higher" if higher_is_better else "lower"
    lo, hi, mean = c.diff.ci_low, c.diff.ci_high, c.diff.mean
    if c.verdict == "insufficient_data" or lo is None or hi is None or mean is None or released is None:
        return MetricGate(name, direction, "insufficient", c.n_pairs, released, candidate, None, None, None, margin,
                          None, None)  # fmt: skip
    # Orient: positive is better. A lower-is-better metric flips the sign and swaps the bounds.
    o_mean, o_lo, o_hi = (mean, lo, hi) if sign > 0 else (-mean, -hi, -lo)
    allowed = margin.value * abs(released) if margin.relative else margin.value
    passed = o_lo > -allowed
    return MetricGate(
        name, direction, "pass" if passed else "fail", c.n_pairs, released, candidate, o_mean, o_lo, o_hi, margin,
        allowed, None if passed else -allowed - o_lo,
    )  # fmt: skip


def evaluate_ledger(ledger, artifacts, experiment_id: str, margins: Mapping[str, Margin]) -> GateResult:
    """`evaluate` over an experiment in a local ledger (what `maef agent promote --gate-experiment` reads)."""
    from .experiments import service
    from .experiments.results import build_table

    try:
        record = service.get(ledger, experiment_id)
    except service.ExperimentError:
        raise GateError(f"unknown experiment: {experiment_id}") from None
    spec = spec_mod.ExperimentSpec.model_validate(yaml.safe_load(service.spec_text(ledger, experiment_id)))
    table = build_table(ledger, artifacts, experiment_id)
    return evaluate(spec, table, margins, experiment_id=experiment_id, status=record.status)


def same_definition(definitions, spec: spec_mod.ExperimentSpec, pinned) -> bool:
    """Does the gate's candidate arm hold the same effective definition as `pinned`? Content, not names: a
    variant and the base it was baked into compare equal."""
    arm = spec.arms[CANDIDATE]
    try:
        tested = definitions.resolve(arm.agent, revision=arm.revision, overrides=arm.overrides)
    except Exception:  # noqa: BLE001  # any resolve failure means the gate's candidate cannot be shown to match
        return False
    return spec_mod._fingerprint(tested, tested.agent) == spec_mod._fingerprint(pinned, pinned.agent)
