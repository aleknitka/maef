"""Attribution for factorial experiments (phase 4.6): which factor, or pair of factors, moved a metric.

Two halves, so the server never needs the statistics stack:

- `build_table` (server side, from stored data only) turns a finished `design: factorial` experiment and a metric
  into a long table: one row per finished scored run with the level of every factor and the instance
  (seed and noise). Infrastructure losses, abandoned slots and runs without a stored score are left out, exactly as
  in `report.build_report`.
- `fit` (client side, needs statsmodels, imported lazily) fits main effects and all two-way interactions, effect
  coded (sum to zero), with the instance as the random effect, and returns an `AttributionReport`.

Coding. For a factor with levels L1..Lk (file order) there are k-1 columns, one per level L2..Lk: +1 for that
level, -1 for L1, 0 for the others. For a two-level factor the coefficient is therefore half the usual
"effect" (L2 minus L1), and `effect_*` reports the full difference. An interaction column is the product of
two such columns. Terms that the data cannot tell apart (a fractional design, or cells that are missing) are not
estimated: they are listed as aliased with the term they equal.

Models, chosen by the metric's kind (registry unit `1/0` is binary; an external metric is binary when every
value is 0 or 1):

- continuous: a linear mixed model, `MixedLM` with REML and a random intercept per instance, fitted to the mean
  of the repeats of each arm on each instance (as `stats` does: repeats of one arm on one instance are replicates,
  not independent draws). CIs are Wald (z) intervals from the model's standard errors.
- binary: a logistic GEE, `GEE` with the Binomial family, an exchangeable working correlation clustered by
  instance, on the run rows. Coefficients are population-averaged (marginal) log-odds; CIs are Wald intervals from
  the bias-reduced (Mancl and DeRouen) sandwich covariance, which stays valid if the working correlation is wrong
  and is better behind small numbers of instances than the plain sandwich. This was preferred to
  `BinomialBayesMixedGLM`, whose variational posterior is known to understate uncertainty. A GEE has no variance
  components, so the variance shares of a binary metric come from a linear mixed model on the 0/1 cell means and are
  labelled as such.

Variance shares: the variance of the fixed-effect predictions (all factors and interactions together), the
instance variance and the residual variance, as shares of their sum.
"""

import logging
import math
import warnings
from dataclasses import dataclass
from datetime import UTC, datetime
from statistics import NormalDist
from typing import Any, Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict

from ..endings import ending_of, is_loss
from ..ledger import Ledger
from ..scoring import resolve_name
from ..scoring import service as scoring_service
from . import service
from .report import TERMINAL, _latest
from .spec import ExperimentSpec

CI = 0.95
MIN_INSTANCES = 6
INSTALL_HINT = "install with: uv pip install 'maef-control-plane[stats]' (or uv sync --extra stats in a checkout)"
NOT_FACTORIAL = "attribution needs design: factorial"


class AttributionError(Exception):
    """Something the user can act on: the message is printed as is."""


class StatsUnavailable(AttributionError):
    def __init__(self) -> None:
        super().__init__(f"attribution needs statsmodels; {INSTALL_HINT}")


def require_statsmodels() -> None:
    """Raises `StatsUnavailable` unless statsmodels is importable. Nothing else in MAEF imports it."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # statsmodels still uses pandas API that pandas 3 deprecates
            import statsmodels.api  # noqa: F401
    except ImportError as exc:
        raise StatsUnavailable from exc


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


# --- the long table (server side) ---


class TableRow(_Model):
    run_id: str
    arm: str
    seed: int
    noise: int
    repeat: int
    instance: str  # `<seed>:<noise>`: the unit the arms are paired on
    levels: dict[str, str]  # factor -> level
    value: float


class AttributionTable(_Model):
    experiment_id: str
    metric: str
    binary: bool
    status: str
    factors: dict[str, list[str]]  # factor -> levels, first level first (the -1 level)
    cells: dict[str, dict[str, str]]  # arm -> {factor: level}: the cells the design has
    fraction: dict[str, Any] | None
    rows: list[TableRow]


def _finite(x: Any) -> float | None:
    return float(x) if x is not None and math.isfinite(float(x)) else None


def build_table(ledger: Ledger, artifacts, experiment_id: str, metric: str, *, runs=None) -> AttributionTable:
    """The long table of an experiment and metric, from stored data. Raises `service.ExperimentError`: 404 for an
    unknown experiment, 409 `not_factorial` for a design that is not factorial, 400 `unknown_metric`."""
    record = service.get(ledger, experiment_id)
    spec = ExperimentSpec.model_validate(yaml.safe_load(service.spec_text(ledger, experiment_id)))
    if spec.design != "factorial" or spec.factors is None:
        raise service.ExperimentError(409, "not_factorial", NOT_FACTORIAL)
    if metric not in spec.metrics:
        raise service.ExperimentError(
            400,
            "unknown_metric",
            f"metric {metric!r} is not one of the experiment's metrics: {', '.join(spec.metrics)}",
        )
    definition = resolve_name(metric)
    cells = spec.factorial_cells()
    facts = ledger.experiment_run_facts(experiment_id)
    if definition is not None:
        counted = [
            row["run_id"]
            for row in facts
            if row["status"] in TERMINAL and not is_loss(ending_of(row["terminal_reason"]))
        ]
        profiles = service._profiles_or_none(ledger, runs, experiment_id) if runs is not None else None
        pricing = scoring_service.Pricing(runs, {experiment_id: profiles} if profiles is not None else {})
        try:
            scoring_service.ensure_scored(ledger, artifacts, pricing, counted, [definition.name])
        except Exception as exc:  # noqa: BLE001  # use whatever rows exist, as the report does
            logging.getLogger("maef.scoring").warning("scoring for the attribution failed: %s", type(exc).__name__)
        stored = ledger.scores_for_runs(counted, [definition.name])
        values = {run_id: row["value"] for (run_id, _), row in stored.items() if row["version"] == definition.version}
    else:
        values = {s["run_id"]: s["value"] for s in ledger.experiment_scores(experiment_id) if s["metric"] == metric}
    rows: list[TableRow] = []
    for s in _latest(ledger.experiment_slots(experiment_id)):
        if s.state == "abandoned" or s.run_id is None or s.run_status not in TERMINAL or s.ending != "agent":
            continue
        value = _finite(values.get(s.run_id))
        if value is None or s.arm not in cells:
            continue
        rows.append(
            TableRow(
                run_id=s.run_id,
                arm=s.arm,
                seed=s.seed,
                noise=s.noise,
                repeat=s.repeat,
                instance=f"{s.seed}:{s.noise}",
                levels=cells[s.arm],
                value=value,
            )
        )
    binary = definition.unit == "1/0" if definition is not None else bool(rows) and all(r.value in (0, 1) for r in rows)
    info = spec.fraction_info()
    return AttributionTable(
        experiment_id=record.id,
        metric=metric,
        binary=binary,
        status=record.status,
        factors={f: list(levels) for f, levels in spec.factors.items()},
        cells=cells,
        fraction=info.to_dict() if info is not None else None,
        rows=rows,
    )


# --- the report (client side) ---


class EffectOut(_Model):
    term: str  # `model[b]` or `model[b]:skills[on]`
    kind: Literal["main", "interaction"]
    factors: list[str]
    estimate: float | None  # the coefficient: log-odds for a binary metric, metric units otherwise
    se: float | None
    ci_low: float | None
    ci_high: float | None
    p_value: float | None
    within_noise: bool | None  # the interval covers 0
    effect_estimate: float | None  # the full difference L2 - L1, when every factor in the term has 2 levels
    effect_ci_low: float | None
    effect_ci_high: float | None
    aliased_with: list[str]  # not estimated: identical to these terms in the data


class VarianceShares(_Model):
    scale: str
    fixed: float | None  # the factors and interactions together
    instance: float | None
    residual: float | None
    variance_fixed: float | None
    variance_instance: float | None
    variance_residual: float | None


class CellOut(_Model):
    arm: str
    levels: dict[str, str]
    n_runs: int
    n_instances: int
    mean: float | None


class AttributionReport(_Model):
    experiment_id: str
    metric: str
    status: str
    kind: Literal["binary", "continuous"]
    model: str
    ci_method: str
    ci: float
    scale: str
    n_obs: int  # runs in the table
    n_fit: int  # rows the model was fitted to
    n_instances: int
    converged: bool
    factors: dict[str, list[str]]
    fraction: dict[str, Any] | None
    effects: list[EffectOut]
    variance: VarianceShares
    cells: list[CellOut]
    missing_cells: list[str]  # arms of the design with no finished scored run
    balanced: bool
    generated_at: str
    warnings: list[str]


@dataclass
class _Design:
    names: list[str]
    kinds: list[str]
    members: list[list[str]]  # the factors in each term
    columns: list[Any]  # numpy arrays
    two_level: list[bool]


def _build_design(np, idx, factors: dict[str, list[str]]) -> _Design:
    """Effect-coded columns: mains for levels 2..k of each factor, then every product of two mains of different
    factors. `idx[:, j]` is the level index of factor j on each row."""
    names, kinds, members, cols, two = [], [], [], [], []
    mains: list[tuple[str, str, Any]] = []
    for j, (f, levels) in enumerate(factors.items()):
        for lv in range(1, len(levels)):
            col = np.where(idx[:, j] == lv, 1.0, np.where(idx[:, j] == 0, -1.0, 0.0))
            mains.append((f, f"{f}[{levels[lv]}]", col))
    for f, name, col in mains:
        names.append(name)
        kinds.append("main")
        members.append([f])
        cols.append(col)
        two.append(len(factors[f]) == 2)
    for i, (f, name, col) in enumerate(mains):
        for g, other, ocol in mains[i + 1 :]:
            if f == g:
                continue
            names.append(f"{name}:{other}")
            kinds.append("interaction")
            members.append([f, g])
            cols.append(col * ocol)
            two.append(len(factors[f]) == 2 and len(factors[g]) == 2)
    return _Design(names, kinds, members, cols, two)


def _independent(np, columns: list[Any], names: list[str]) -> tuple[list[int], dict[int, list[str]]]:
    """Columns (after the intercept) that add rank, in order, and for each dropped one the kept terms it equals."""
    n = len(columns[0]) if columns else 0
    kept_idx: list[int] = []
    aliased: dict[int, list[str]] = {}
    basis = [np.ones(n)]
    for i, col in enumerate(columns):
        a = np.column_stack(basis)
        coef, *_ = np.linalg.lstsq(a, col, rcond=None)
        resid = col - a @ coef
        if float(np.linalg.norm(resid)) <= 1e-8 * max(1.0, float(np.linalg.norm(col))):
            used = [names[kept_idx[j]] for j in range(len(kept_idx)) if abs(coef[j + 1]) > 1e-8]
            aliased[i] = used or ["the intercept"]
        else:
            kept_idx.append(i)
            basis.append(col)
    return kept_idx, aliased


def _fit_linear(sm, np, y, x, groups) -> tuple[Any, bool]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = sm.MixedLM(y, x, groups=groups).fit(reml=True)
    return res, bool(getattr(res, "converged", True))


def _shares(np, x, res, params) -> VarianceShares:
    fixed = float(np.var(x[:, 1:] @ params[1:])) if x.shape[1] > 1 else 0.0
    instance = float(np.asarray(res.cov_re)[0, 0])
    residual = float(res.scale)
    total = fixed + instance + residual
    share = (lambda v: v / total) if total > 0 else (lambda _v: None)
    return VarianceShares(
        scale="metric units squared",
        fixed=_finite(share(fixed)),
        instance=_finite(share(instance)),
        residual=_finite(share(residual)),
        variance_fixed=_finite(fixed),
        variance_instance=_finite(instance),
        variance_residual=_finite(residual),
    )


def fit(table: AttributionTable, *, generated_at: str | None = None) -> AttributionReport:
    """Fit the model to a long table. Raises `StatsUnavailable` without statsmodels and `AttributionError` when
    the data cannot support a fit (fewer than 2 instances, no variation, a model that does not converge)."""
    require_statsmodels()
    import numpy as np
    import statsmodels.api as sm

    factors = table.factors
    names_f = list(factors)
    rows = table.rows
    if len({r.instance for r in rows}) < 2:
        raise AttributionError(f"attribution needs at least 2 instances with scored runs; found {len(rows)} run(s)")
    kind: Literal["binary", "continuous"] = "binary" if table.binary else "continuous"
    inst_ids = {n: i for i, n in enumerate(sorted({r.instance for r in rows}))}

    def encode(rs: list[tuple[dict[str, str], str, float]]):
        idx = np.array([[factors[f].index(lv[f]) for f in names_f] for lv, _, _ in rs], dtype=int)
        groups = np.array([inst_ids[i] for _, i, _ in rs], dtype=int)
        y = np.array([v for _, _, v in rs], dtype=float)
        return idx, groups, y

    run_rows = [(r.levels, r.instance, r.value) for r in rows]
    # cell means over the repeats of one arm on one instance
    sums: dict[tuple[str, str], list[float]] = {}
    levels_of: dict[tuple[str, str], dict[str, str]] = {}
    for r in rows:
        sums.setdefault((r.arm, r.instance), []).append(r.value)
        levels_of[(r.arm, r.instance)] = r.levels
    mean_rows = [(levels_of[k], k[1], math.fsum(v) / len(v)) for k, v in sums.items()]

    fit_rows = run_rows if kind == "binary" else mean_rows
    idx, groups, y = encode(fit_rows)
    if float(np.ptp(y)) == 0.0:
        raise AttributionError(f"metric {table.metric} has the same value in every run: nothing to attribute")
    design = _build_design(np, idx, factors)
    kept, aliased = _independent(np, design.columns, design.names)
    x = np.column_stack([np.ones(len(y)), *[design.columns[i] for i in kept]])
    if len(y) <= x.shape[1]:
        raise AttributionError(
            f"not enough data: {len(y)} observation(s) for {x.shape[1]} coefficients; more instances or cells needed"
        )
    z = NormalDist().inv_cdf(0.5 + CI / 2)

    warns: list[str] = []
    try:
        if kind == "binary":
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                res = sm.GEE(
                    y, x, groups=groups, family=sm.families.Binomial(), cov_struct=sm.cov_struct.Exchangeable()
                ).fit(cov_type="bias_reduced")
            params, bse = np.asarray(res.params), np.asarray(res.bse)
            converged = bool(getattr(res, "converged", True))
            midx, mgroups, my = encode(mean_rows)
            mcols = _build_design(np, midx, factors).columns
            mx = np.column_stack([np.ones(len(my)), *[mcols[i] for i in kept]])
            lin, lin_ok = _fit_linear(sm, np, my, mx, mgroups)
            variance = _shares(np, mx, lin, np.asarray(lin.fe_params))
            variance = variance.model_copy(update={"scale": "0/1 outcome (linear mixed model on cell means)"})
            if not lin_ok:
                warns.append("the variance shares did not converge")
            model = "logistic GEE, exchangeable correlation clustered by instance"
            ci_method = "Wald interval from the bias-reduced (Mancl-DeRouen) sandwich covariance"
            scale = "log-odds (population averaged)"
        else:
            res, converged = _fit_linear(sm, np, y, x, groups)
            params, bse = np.asarray(res.fe_params), np.asarray(res.bse_fe)
            variance = _shares(np, x, res, params)
            model = "linear mixed model (REML), random intercept per instance, on arm-by-instance means"
            ci_method = "Wald interval from the model's standard errors"
            scale = "metric units"
    except (ValueError, np.linalg.LinAlgError, ArithmeticError) as exc:
        raise AttributionError(f"the model could not be fitted: {type(exc).__name__}: {exc}") from exc
    if not converged:
        warns.append("the model did not report convergence: treat the estimates with caution")
    if not (np.all(np.isfinite(params)) and np.all(np.isfinite(bse))):
        raise AttributionError(
            "the model could not be fitted: non-finite estimates (perfect separation or no variation)"
        )

    effects: list[EffectOut] = []
    position = {i: j + 1 for j, i in enumerate(kept)}
    for i, term in enumerate(design.names):
        if i in aliased:
            effects.append(
                EffectOut(
                    term=term,
                    kind=cast(Literal["main", "interaction"], design.kinds[i]),
                    factors=design.members[i],
                    estimate=None,
                    se=None,
                    ci_low=None,
                    ci_high=None,
                    p_value=None,
                    within_noise=None,
                    effect_estimate=None,
                    effect_ci_low=None,
                    effect_ci_high=None,
                    aliased_with=aliased[i],
                )
            )
            continue
        est, se = float(params[position[i]]), float(bse[position[i]])
        lo, hi = est - z * se, est + z * se
        p = 2 * (1 - NormalDist().cdf(abs(est / se))) if se > 0 else None
        two = design.two_level[i]
        effects.append(
            EffectOut(
                term=term,
                kind=cast(Literal["main", "interaction"], design.kinds[i]),
                factors=design.members[i],
                estimate=_finite(est),
                se=_finite(se),
                ci_low=_finite(lo),
                ci_high=_finite(hi),
                p_value=_finite(p),
                within_noise=lo <= 0 <= hi,
                effect_estimate=_finite(2 * est) if two else None,
                effect_ci_low=_finite(2 * lo) if two else None,
                effect_ci_high=_finite(2 * hi) if two else None,
                aliased_with=[],
            )
        )

    # n per cell and the cells of the design that have no data
    cells: list[CellOut] = []
    missing: list[str] = []
    for arm, levels in table.cells.items():
        own = [r for r in rows if r.arm == arm]
        cells.append(
            CellOut(
                arm=arm,
                levels=levels,
                n_runs=len(own),
                n_instances=len({r.instance for r in own}),
                mean=_finite(math.fsum(r.value for r in own) / len(own)) if own else None,
            )
        )
        if not own:
            missing.append(arm)
    counts = {c.n_runs for c in cells}
    balanced = not missing and len(counts) == 1
    if missing:
        warns.append(f"{len(missing)} cell(s) of the design have no finished scored run: {', '.join(missing)}")
    dropped = [e.term for e in effects if e.aliased_with]
    if dropped:
        warns.append("not estimated (identical to another term in this design): " + ", ".join(dropped))
    n_instances = len(inst_ids)
    if n_instances < MIN_INSTANCES:
        warns.append(f"fewer than {MIN_INSTANCES} instances: the intervals are unreliable")
    if table.status != "finished":
        warns.append("attribution on an unfinished experiment")
    return AttributionReport(
        experiment_id=table.experiment_id,
        metric=table.metric,
        status=table.status,
        kind=kind,
        model=model,
        ci_method=ci_method,
        ci=CI,
        scale=scale,
        n_obs=len(rows),
        n_fit=len(y),
        n_instances=n_instances,
        converged=converged,
        factors=factors,
        fraction=table.fraction,
        effects=effects,
        variance=variance,
        cells=cells,
        missing_cells=missing,
        balanced=balanced,
        generated_at=generated_at or datetime.now(UTC).isoformat(timespec="seconds"),
        warnings=warns,
    )


# --- text ---


def _num(x: float | None) -> str:
    return "-" if x is None else f"{x:.3g}"


def render_text(report: AttributionReport) -> str:
    lines = [
        f"experiment: {report.experiment_id}",
        f"metric: {report.metric} ({report.kind}; {report.scale})",
        f"model: {report.model}",
        f"intervals: {int(report.ci * 100)}% {report.ci_method}",
        f"observations: {report.n_obs} runs over {report.n_instances} instances"
        + ("" if report.n_fit == report.n_obs else f" ({report.n_fit} rows fitted)"),
        "",
        "effects (effect coded; the first level of each factor is the -1 level):",
    ]
    rows = [["term", "estimate", "95% CI", "p", "verdict"]]
    for e in report.effects:
        if e.aliased_with:
            rows.append([e.term, "-", "-", "-", "not estimated: same as " + ", ".join(e.aliased_with)])
            continue
        verdict = "within noise" if e.within_noise else "clear of noise"
        rows.append([e.term, _num(e.estimate), f"[{_num(e.ci_low)}, {_num(e.ci_high)}]", _num(e.p_value), verdict])
    widths = [max(len(r[i]) for r in rows) for i in range(5)]
    lines += ["  " + "  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in rows]
    full = [e for e in report.effects if e.effect_estimate is not None]
    if full:
        lines += ["", "full two-level effects (second level minus first):"]
        lines += [
            f"  {e.term}: {_num(e.effect_estimate)} [{_num(e.effect_ci_low)}, {_num(e.effect_ci_high)}]" for e in full
        ]
    v = report.variance
    lines += [
        "",
        f"variance shares ({v.scale}): factors {_num(v.fixed)}, instance {_num(v.instance)}, "
        f"residual {_num(v.residual)}",
        "",
        "cells:",
    ]
    cell_rows = [["arm", "runs", "instances", "mean"]]
    cell_rows += [[c.arm, str(c.n_runs), str(c.n_instances), _num(c.mean)] for c in report.cells]
    cw = [max(len(r[i]) for r in cell_rows) for i in range(4)]
    lines += ["  " + "  ".join(c.ljust(w) for c, w in zip(r, cw, strict=True)).rstrip() for r in cell_rows]
    if report.missing_cells:
        lines.append("missing cells: " + ", ".join(report.missing_cells))
    lines += [f"warning: {w}" for w in report.warnings]
    return "\n".join(lines)
