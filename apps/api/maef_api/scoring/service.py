"""Scoring a run: build `RunData` from the ledger and the artifact store, score it, store the rows.

Nothing here starts a sandbox or calls a model: scoring reads what the run already recorded (events, the
transcript artifact, stored grades). That is what makes a rescore after a metric changes cheap and safe.
"""

import logging
from collections.abc import Callable, Iterable

from ..artifacts import ArtifactError
from ..experiments.cost import cost_of, price_kind
from ..ledger import Ledger, UnknownExperiment, UnknownRun
from ..models import ModelEndpointProfile, RunRecord
from .registry import MetricDef, Price, RunData, ScoreRow, list_metrics, resolve_name, score_run

TRANSCRIPT = "transcript.jsonl"
TERMINAL = ("succeeded", "failed", "cancelled")
_log = logging.getLogger("maef.scoring")


class ScoringError(Exception):
    """A request the transport turns into a response: `status`, a machine `code` and a message."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def metric_defs(names: Iterable[str] | None) -> list[MetricDef]:
    """The latest version of each named metric (all registered metrics when `names` is None).
    Raises ScoringError 422 `unknown_metric` for a name that is not registered."""
    if names is None:
        return list_metrics()
    out, unknown = [], []
    for name in dict.fromkeys(names):
        found = resolve_name(name)
        if found is None:
            unknown.append(name)
        elif found not in out:  # an alias and its target name one metric
            out.append(found)
    if unknown:
        raise ScoringError(422, "unknown_metric", f"Unknown metric: {', '.join(map(str, unknown))}")
    return out  # type: ignore[return-value]


class Pricing:
    """The price callback of a run, from the model profile its cost is priced with.

    A run of an experiment uses its arm's profile (resolved by the server's definitions, the same way the
    experiment's spend is). Any other run uses the profile its definition resolves to now, but only when that
    is the profile the run was pinned to (same digest); otherwise there is no price. A profile with no
    pricing gives no price either (`cost_usd` is then None, never a guess)."""

    def __init__(self, runs, arm_profiles: dict[str, dict[str, ModelEndpointProfile]] | None = None):
        self.runs = runs
        self._arms: dict[str, dict[str, ModelEndpointProfile]] = dict(arm_profiles or {})

    def profile_of(self, record: RunRecord) -> ModelEndpointProfile | None:
        if self.runs is None:
            return None
        try:
            if record.experiment is not None:
                exp = record.experiment.id
                if exp not in self._arms:
                    from ..experiments.run import LocalBackend  # late: experiments imports this package

                    self._arms[exp] = LocalBackend(self.runs.ledger, self.runs).arm_profiles(exp)
                return self._arms[exp].get(record.experiment.arm or "")
            if record.kind != "agent":
                return None
            ref = record.agent_id + (f"@{record.variant}" if record.variant else "")
            pinned = self.runs.definitions.resolve(ref)
            return pinned.profile if pinned.profile_digest == record.profile_digest else None
        except Exception:  # noqa: BLE001  # definitions changed or are missing: no price
            return None

    def for_run(self, record: RunRecord) -> Price | None:
        profile = self.profile_of(record)
        if profile is None or price_kind(profile) == "unknown":
            return None
        return lambda tokens: cost_of(tokens, profile.pricing)


def build_run_data(
    ledger: Ledger,
    artifacts,
    run_id: str,
    price: Price | None = None,
    price_for: Callable[[RunRecord], Price | None] | None = None,
) -> RunData | None:
    """RunData for a run, or None when it is unknown. The price is `price`, or else what `price_for` returns
    for the run's record. The transcript is read only when a metric asks for it."""
    inputs = ledger.run_data_inputs(run_id)
    if inputs is None:
        return None
    record, events = inputs
    if price is None and price_for is not None:
        price = price_for(record)

    def transcript() -> str | None:
        if artifacts is None:
            return None
        for ref in ledger.artifacts(run_id):
            if ref.name == TRANSCRIPT:
                try:
                    return artifacts.read(ref).decode("utf-8", errors="replace")
                except ArtifactError:
                    return None
        return None

    return RunData(run=record, events=events, grades=ledger.run_grades(run_id), price=price, loader=transcript)


def score_and_store(
    ledger: Ledger,
    artifacts,
    run_id: str,
    metrics: Iterable[str] | None = None,
    price: Price | None = None,
    *,
    pricing: "Pricing | None" = None,
) -> list[ScoreRow]:
    """Score the run with the latest version of `metrics` (default: every registered metric) and upsert the
    rows. `price` prices `cost_usd`; `pricing` instead takes it from the run's own model profile. Rows of
    other versions are left alone. Raises UnknownRun, or ScoringError for an unknown metric."""
    defs = metric_defs(metrics)
    data = build_run_data(ledger, artifacts, run_id, price, pricing.for_run if pricing is not None else None)
    if data is None:
        raise UnknownRun(run_id)
    rows = score_run(data, defs)
    ledger.record_run_scores(run_id, rows)
    return rows


def score_terminal(ledger: Ledger, artifacts, runs, run_id: str) -> None:
    """The automatic hook: score a just-settled run with every latest metric. Never raises."""
    try:
        score_and_store(ledger, artifacts, run_id, pricing=Pricing(runs))
    except Exception as exc:  # noqa: BLE001  # scoring must never affect a settled run
        _log.warning("scoring %s failed: %s: %s", run_id, type(exc).__name__, str(exc)[:200])


def ensure_scored(ledger: Ledger, artifacts, pricing: Pricing, run_ids: list[str], names: Iterable[str]) -> None:
    """Score the terminal runs among `run_ids` that lack a stored row at the latest version of any of `names`
    (a run settled where the hook was not installed, or a metric version bumped since). Scores only the
    missing metrics."""
    defs = metric_defs(names)
    if not defs:
        return
    stored = {(rid, m["metric"]): m["version"] for rid in run_ids for m in ledger.run_scores(rid)}
    for rid in run_ids:
        missing = [d.name for d in defs if stored.get((rid, d.name), 0) < d.version]
        if missing and ledger.status(rid) in TERMINAL:
            score_and_store(ledger, artifacts, rid, missing, pricing=pricing)


def rescore(
    ledger: Ledger,
    artifacts,
    runs,
    *,
    run_id: str | None = None,
    experiment_id: str | None = None,
    metrics: Iterable[str] | None = None,
) -> dict:
    """Score a run, or every finished run of an experiment, with the latest versions of `metrics`. Old rows are
    kept. -> {"runs": scored runs, "rows_written", "errors": [{run_id, metric, version, error}]}."""
    if (run_id is None) == (experiment_id is None):
        raise ScoringError(422, "invalid_target", "Give exactly one of run_id or experiment_id.")
    names = None if metrics is None else list(metrics)
    metric_defs(names)  # refuse an unknown name before scoring anything
    if run_id is not None:
        status = ledger.status(run_id)
        if status is None:
            raise ScoringError(404, "run_unknown", f"Unknown run: {run_id}")
        if status not in TERMINAL:
            raise ScoringError(409, "not_terminal", f"Run {run_id} has not finished ({status}).")
        targets = [run_id]
    elif experiment_id is not None:
        try:
            targets = [r for r in ledger.run_ids_of_experiment(experiment_id) if ledger.status(r) in TERMINAL]
        except UnknownExperiment:
            raise ScoringError(404, "experiment_unknown", f"Unknown experiment: {experiment_id}") from None
    else:
        raise ScoringError(422, "invalid_target", "Give exactly one of run_id or experiment_id.")
    pricing = Pricing(runs)
    written, errors = 0, []
    for rid in targets:
        rows = score_and_store(ledger, artifacts, rid, names, pricing=pricing)
        written += len(rows)
        errors += [{"run_id": rid, "metric": r.metric, "version": r.version, "error": r.error} for r in rows if r.error]
    return {"runs": len(targets), "rows_written": written, "errors": errors}
