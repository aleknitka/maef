"""The experiment routes' logic: create from spec text, the detail view, spend, scores and the report.

`main.py` stays a thin transport layer: it maps `ExperimentError` (with its HTTP status and code) to a response.
The ledger holds the state; this module reads it, prices it with the arms' model profiles (resolved by the
server's own definitions) and shapes it.
"""

import logging
from datetime import datetime
from statistics import fmean
from typing import Any

import yaml

from ..definitions import Definitions
from ..endings import ending_of
from ..ledger import AdmissionError, Ledger, UnknownExperiment
from ..models import (
    ArmProgress,
    ExperimentDetail,
    ExperimentProgress,
    ExperimentRecord,
    ExperimentSlot,
    ExperimentSpend,
    ModelEndpointProfile,
    SlotKey,
)
from ..scoring import resolve_name
from ..scoring import service as scoring_service
from .cost import price_kind, pricer, reservation_usd
from .run import LocalBackend, SchedulerError
from .spec import ExperimentSpec, inspect_spec, plan_runs

TERMINAL = ("succeeded", "failed", "cancelled")
REPORT_NOTE = "This summary is replaced by the statistical report (maef#464)."


class ExperimentError(Exception):
    """A refusal the transport turns into a response: `status`, a machine `code`, a message and any `extra`."""

    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def detail(self) -> dict:
        return {"code": self.code, "message": self.message, **self.extra}


def _unknown(experiment_id: str) -> ExperimentError:
    return ExperimentError(404, "experiment_unknown", f"Unknown experiment: {experiment_id}")


def _admission(exc: AdmissionError) -> ExperimentError:
    return ExperimentError(409, exc.code, str(exc))


def create(ledger: Ledger, definitions: Definitions, body, created_by: str) -> ExperimentRecord:
    """Validate the spec text against the server's definitions, plan its slots and store the experiment."""
    try:
        data = yaml.safe_load(body.spec_yaml)
    except yaml.YAMLError as exc:
        raise ExperimentError(
            422, "invalid_spec", "The spec is not valid YAML.", errors=[{"path": "", "message": type(exc).__name__}]
        ) from None
    result = inspect_spec(data, definitions)
    if result.errors or result.spec is None:
        raise ExperimentError(
            422,
            "invalid_spec",
            "The spec is invalid.",
            errors=[{"path": e.path, "message": e.message} for e in result.errors],
        )
    spec = result.spec
    overridden = sorted(n for n, arm in spec.arms.items() if arm.overrides is not None)
    if overridden:
        raise ExperimentError(
            422,
            "overrides_unsupported",
            f"Arms {overridden} carry inline `overrides`, which runs cannot carry yet; use `agent@variant`.",
        )
    arms = {
        a.name: {
            "agent": spec.arms[a.name].agent,
            "fingerprint": a.fingerprint,
            "definition_digest": a.definition_digest,
            "profile_digest": a.profile_digest,
        }
        for a in result.arms
    }
    experiment_id = ledger.create_experiment(
        spec,
        body.spec_yaml.encode("utf-8"),
        arms=arms,
        planned=plan_runs(spec),
        git_rev=body.git_rev,
        created_by=created_by,
        shuffle_seed=body.shuffle_seed,
    )
    return get(ledger, experiment_id)


def get(ledger: Ledger, experiment_id: str) -> ExperimentRecord:
    record = ledger.get_experiment(experiment_id)
    if record is None:
        raise _unknown(experiment_id)
    return record


def spec_text(ledger: Ledger, experiment_id: str) -> str:
    data = ledger.experiment_spec(experiment_id)
    if data is None:
        raise _unknown(experiment_id)
    return data.decode("utf-8")


def arm_profiles(ledger: Ledger, runs, experiment_id: str) -> dict[str, ModelEndpointProfile]:
    """The profile each arm is pinned to, resolved by the server's definitions (the same way `submit` pins)."""
    get(ledger, experiment_id)
    try:
        return LocalBackend(ledger, runs).arm_profiles(experiment_id)
    except SchedulerError as exc:
        raise ExperimentError(409, exc.code, str(exc)) from exc


def _profiles_or_none(ledger: Ledger, runs, experiment_id: str) -> dict[str, ModelEndpointProfile] | None:
    try:
        return arm_profiles(ledger, runs, experiment_id)
    except ExperimentError:
        return None  # definitions changed or are missing: read-only views then carry no prices


def spend(ledger: Ledger, runs, experiment_id: str, profiles=None) -> ExperimentSpend:
    record = get(ledger, experiment_id)
    profiles = profiles if profiles is not None else _profiles_or_none(ledger, runs, experiment_id)
    raw = ledger.experiment_spend(experiment_id, pricer(profiles or {}))
    reserved: float | None = 0.0
    for arm, tokens in raw.reserved_by_arm.items():
        profile = (profiles or {}).get(arm)
        if profile is None or price_kind(profile) == "unknown":
            reserved = None
            break
        reserved += reservation_usd(tokens, profile)
    return ExperimentSpend(
        spent_usd=raw.spent_usd,
        reserved_usd=reserved,
        ceiling_usd=record.ceiling_usd,
        reserved_tokens_in_flight=raw.reserved_tokens_in_flight,
        reserved_by_arm=raw.reserved_by_arm,
        tokens_by_arm=raw.tokens_by_arm,
        reported_runs=raw.reported_runs,
    )


def _latest(slots: list[ExperimentSlot]) -> dict[tuple, ExperimentSlot]:
    latest: dict[tuple, ExperimentSlot] = {}
    for s in slots:
        k = (s.arm, s.seed, s.noise, s.repeat)
        if k not in latest or s.attempt > latest[k].attempt:
            latest[k] = s
    return latest


def _progress(arms: list[str], slots: list[ExperimentSlot]) -> ExperimentProgress:
    by_arm = {a: ArmProgress() for a in arms}
    for s in _latest(slots).values():
        p = by_arm.setdefault(s.arm, ArmProgress())
        if s.state == "abandoned":
            p.abandoned += 1
        elif s.state == "planned" and s.run_id is None:
            p.queued += 1
        elif s.run_status in TERMINAL and s.ending == "infrastructure":
            p.lost += 1
        elif s.run_status in TERMINAL:
            p.done += 1
        else:
            p.in_flight += 1
    parts = list(by_arm.values())
    return ExperimentProgress(
        by_arm=by_arm, total=sum(p.done + p.in_flight + p.queued + p.lost + p.abandoned for p in parts),
        done=sum(p.done for p in parts),
    )  # fmt: skip


def _seconds(row: dict) -> float | None:
    try:
        return (datetime.fromisoformat(row["finished_at"]) - datetime.fromisoformat(row["created_at"])).total_seconds()
    except (TypeError, ValueError):
        return None


def detail(ledger: Ledger, runs, experiment_id: str) -> ExperimentDetail:
    record = get(ledger, experiment_id)
    slots = ledger.experiment_slots(experiment_id)
    progress = _progress(list(record.arms), slots)
    durations = [
        d
        for row in ledger.experiment_run_facts(experiment_id)
        if row["status"] in TERMINAL and ending_of(row["terminal_reason"]) == "agent"
        if (d := _seconds(row)) is not None
    ]
    remaining = sum(p.in_flight + p.queued + p.lost for p in progress.by_arm.values())
    in_flight = sum(p.in_flight for p in progress.by_arm.values())
    eta = fmean(durations) * remaining / max(1, in_flight) if durations else None
    return ExperimentDetail(
        **record.model_dump(),
        slots=slots,
        spend=spend(ledger, runs, experiment_id),
        progress=progress,
        eta_seconds=eta,
    )


def set_status(ledger: Ledger, experiment_id: str, status: str, reason: str | None) -> ExperimentRecord:
    try:
        ledger.set_experiment_status(experiment_id, status, reason)
    except UnknownExperiment:
        raise _unknown(experiment_id) from None
    except AdmissionError as exc:
        raise _admission(exc) from exc
    return get(ledger, experiment_id)


def stop(ledger: Ledger, experiment_id: str, reason: str | None) -> ExperimentRecord:
    """Mark the experiment stopped. A scheduler watching it notices on its next poll and submits nothing more;
    runs already submitted keep going."""
    return set_status(ledger, experiment_id, "stopped", reason or "stopped_by_user")


def add_attempt(ledger: Ledger, key: SlotKey) -> dict:
    try:
        return {"attempt": ledger.add_attempt(key)}
    except AdmissionError as exc:
        raise _admission(exc) from exc


def abandon(ledger: Ledger, key: SlotKey) -> dict:
    try:
        ledger.abandon_slot(key)
    except AdmissionError as exc:
        raise _admission(exc) from exc
    return {"abandoned": True}


def set_ceiling(ledger: Ledger, experiment_id: str, usd: float | None) -> ExperimentRecord:
    try:
        ledger.set_ceiling(experiment_id, usd)
    except UnknownExperiment:
        raise _unknown(experiment_id) from None
    return get(ledger, experiment_id)


def record_scores(ledger: Ledger, experiment_id: str, run_id: str, scores: dict[str, float], source: str) -> dict:
    """Store external scores. A registry metric (or alias) is refused, and then nothing in the batch is stored."""
    for name in scores:
        if resolve_name(name) is not None:
            raise ExperimentError(
                422,
                "registry_metric",
                f"{name} is a registry metric; post a grade (POST /runs/{{id}}/grades) instead",
            )
    try:
        ledger.record_scores(experiment_id, run_id, scores, source)
    except UnknownExperiment:
        raise _unknown(experiment_id) from None
    except AdmissionError as exc:
        raise _admission(exc) from exc
    return {"run_id": run_id, "recorded": sorted(scores)}


# --- the report ---


def _summary(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "mean": None, "min": None, "max": None}
    return {"n": len(values), "mean": fmean(values), "min": min(values), "max": max(values)}


def report(ledger: Ledger, runs, experiment_id: str, artifacts=None) -> dict:
    """Per arm and metric {n, mean, min, max} over runs that ended as the agent's own outcome, plus the losses.
    A spec metric that is in the metric registry (see `scoring`) reads the stored scores at its latest version,
    scoring the runs that lack one first; `versions` says which. Any other metric reads the external scores
    posted to the experiment. A stand-in for maef#464."""
    record = get(ledger, experiment_id)
    spec = ExperimentSpec.model_validate(yaml.safe_load(spec_text(ledger, experiment_id)))
    profiles = _profiles_or_none(ledger, runs, experiment_id)
    facts = ledger.experiment_run_facts(experiment_id)
    defs = {m: d for m in spec.metrics if (d := resolve_name(m)) is not None}
    pricing = scoring_service.Pricing(runs, {experiment_id: profiles} if profiles is not None else {})
    counted = [
        row["run_id"]
        for row in facts
        if row["status"] in TERMINAL and ending_of(row["terminal_reason"]) != "infrastructure"
    ]
    try:
        scoring_service.ensure_scored(ledger, artifacts, pricing, counted, [d.name for d in defs.values()])
    except Exception as exc:  # noqa: BLE001  # render from whatever rows exist
        logging.getLogger("maef.scoring").warning("scoring for the report failed: %s", type(exc).__name__)
    registry_scores = ledger.scores_for_runs(counted, [d.name for d in defs.values()])
    external: dict[tuple[str, str], float] = {
        (s["run_id"], s["metric"]): s["value"] for s in ledger.experiment_scores(experiment_id)
    }
    abandoned = {a: 0 for a in spec.arms}
    for s in ledger.experiment_slots(experiment_id):
        if s.state == "abandoned":
            abandoned[s.arm] = abandoned.get(s.arm, 0) + 1
    arms = list(spec.arms)
    values: dict[str, dict[str, list[float]]] = {a: {m: [] for m in spec.metrics} for a in arms}
    losses = {a: {"infrastructure_losses": 0, "abandoned": abandoned.get(a, 0), "failed": 0} for a in arms}
    for row in facts:
        arm = row["arm"]
        if arm not in values or row["status"] not in TERMINAL:
            continue
        ending = ending_of(row["terminal_reason"])
        if ending == "infrastructure":
            losses[arm]["infrastructure_losses"] += 1
            continue
        if row["slot_state"] == "abandoned":
            continue
        if row["status"] == "failed":
            losses[arm]["failed"] += 1
        for metric in spec.metrics:
            if metric in defs:
                stored = registry_scores.get((row["run_id"], defs[metric].name))
                value = stored["value"] if stored else None
            else:
                value = external.get((row["run_id"], metric))
            if value is not None:
                values[arm][metric].append(float(value))
    return {
        "experiment_id": experiment_id,
        "status": record.status,
        "stop_reason": record.stop_reason,
        "metrics": list(spec.metrics),
        "versions": {m: (defs[m].version if m in defs else None) for m in spec.metrics},
        "arms": {a: {m: _summary(v) for m, v in per.items()} for a, per in values.items()},
        "losses": losses,
        "notes": [REPORT_NOTE],
    }
