"""The experiment routes' logic: create from spec text, the detail view, spend, scores and the report.

`main.py` stays a thin transport layer: it maps `ExperimentError` (with its HTTP status and code) to a response.
The ledger holds the state; this module reads it, prices it with the arms' model profiles (resolved by the
server's own definitions) and shapes it.
"""

import json
from datetime import datetime
from statistics import fmean
from typing import Any

import yaml

from .. import lockfile
from ..artifacts import ArtifactError
from ..definitions import Definitions
from ..endings import ending_of, is_loss
from ..ledger import AdmissionError, Ledger, UnknownExperiment
from ..models import (
    ArmProgress,
    ExperimentDetail,
    ExperimentListItem,
    ExperimentProgress,
    ExperimentRecord,
    ExperimentSlot,
    ExperimentSpend,
    ModelEndpointProfile,
    SlotKey,
)
from ..scoring import resolve_name
from ..search import Filters
from ..variants import split_ref
from .cost import price_kind, pricer, reservation_usd
from .run import LocalBackend, SchedulerError
from .spec import ExperimentSpec, inspect_spec, plan_runs

TERMINAL = ("succeeded", "failed", "cancelled")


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


def create(ledger: Ledger, definitions: Definitions, body, created_by: str, client: str = "api") -> ExperimentRecord:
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
    if not (body.no_lock or lockfile.unlocked_by_env()):
        for arm in spec.arms.values():
            if arm.revision is not None:
                continue  # a committed revision is pinned by git, and a run at a revision skips the lock too
            try:
                lockfile.enforce(definitions, arm.agent)
            except lockfile.LockError as exc:
                raise ExperimentError(409, exc.code, f"arm agent {arm.agent}: {exc.message}") from None
    arms = {
        a.name: {
            "agent": spec.arms[a.name].agent,
            "fingerprint": a.fingerprint,
            "definition_digest": a.definition_digest,
            "profile_digest": a.profile_digest,
        }
        for a in result.arms
    }
    planned = plan_runs(spec)
    test_use = _test_use(spec, planned, body, created_by, client)
    experiment_id = ledger.create_experiment(
        spec,
        body.spec_yaml.encode("utf-8"),
        arms=arms,
        planned=planned,
        git_rev=body.git_rev,
        created_by=created_by,
        shuffle_seed=body.shuffle_seed,
        test_use=test_use,
        model_profiles=sorted({str(a.factors["model_profile"][0]) for a in result.arms}),
    )
    return get(ledger, experiment_id)


def agents_key(arm_agents: list[str]) -> str:
    """The agent(s) of an experiment as the ledger keys test-split uses: sorted base agent ids, comma-joined."""
    return ",".join(sorted({split_ref(a)[0] for a in arm_agents}))


def _test_use(spec: ExperimentSpec, planned, body, principal: str, client: str) -> dict | None:
    """The test-split use of a create, or None when the plan holds no test seed. A spec that never opted in to
    splits (no `split`, no `splits`) is not guarded (it ran every seed before maef#450 and keeps doing so) but its
    test seeds are counted: the use is recorded with `acknowledged` False. Otherwise refuses with 409
    `test_split_requires_ack` without `use_test_split` AND a non-blank reason."""
    seeds = {p.seed for p in planned if p.split == "test"}
    if not seeds:
        return None
    if not spec.uses_splits:  # not guarded, but counted: recorded as an unacknowledged use
        return {
            "agents": agents_key([a.agent for a in spec.arms.values()]),
            "family": spec.task.family,
            "seed_count": len(seeds),
            "why": "",
            "acknowledged": False,
            "principal": principal,
            "client": client,
        }
    why = (body.test_split_why or "").strip()
    if not body.use_test_split or not why:
        raise ExperimentError(
            409,
            "test_split_requires_ack",
            f"The plan includes {len(seeds)} test-split seed(s). Acknowledge with use_test_split and a "
            "test_split_why (CLI: --use-test-split --reason TEXT).",
            test_seeds=len(seeds),
        )
    return {
        "agents": agents_key([a.agent for a in spec.arms.values()]),
        "family": spec.task.family,
        "seed_count": len(seeds),
        "why": why,
        "acknowledged": True,
        "principal": principal,
        "client": client,
    }


def get(ledger: Ledger, experiment_id: str) -> ExperimentRecord:
    record = ledger.get_experiment(experiment_id)
    if record is None:
        raise _unknown(experiment_id)
    return record


def headline_of(ledger: Ledger, artifacts, experiment_id: str, metric: str | None = None) -> dict | None:
    """The headline of the newest stored JSON report, or None (no stored report, or its bytes are gone). Reads
    only what is stored: a list never builds a report."""
    stored = ledger.latest_experiment_report(experiment_id, "json")
    if stored is None or artifacts is None:
        return None
    try:
        report = json.loads(artifacts.read(stored["digest"]))
    except (ArtifactError, ValueError):
        return None
    comparisons = report.get("comparisons") or []
    pick = next((c for c in comparisons if metric and c.get("metric") == metric), None) or (
        comparisons[0] if comparisons else None
    )
    if pick is None:
        return None
    return {
        "metric": pick.get("metric"),
        "arm": pick.get("arm"),
        "baseline": pick.get("baseline"),
        "diff": (pick.get("diff") or {}).get("mean"),
        "verdict": pick.get("verdict"),
    }


def search(
    ledger: Ledger, artifacts, filters: Filters, *, limit: int | None = None, offset: int = 0
) -> list[ExperimentListItem]:
    """The experiments matching `filters`, newest first, each with its arm count, run count and stored headline."""
    records = ledger.list_experiments(filters, limit=limit, offset=offset)
    counts = ledger.experiment_run_counts([r.id for r in records])
    return [
        ExperimentListItem(
            **r.model_dump(),
            arm_count=len(r.arms),
            run_count=counts.get(r.id, 0),
            headline=headline_of(ledger, artifacts, r.id, filters.metric),
        )
        for r in records
    ]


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
        judge_usd=raw.judge_usd,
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
        elif s.run_status in TERMINAL and is_loss(s.ending):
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
    try:
        spec = ExperimentSpec.model_validate(yaml.safe_load(spec_text(ledger, experiment_id)))
        uses, unack = ledger.test_split_uses(agents_key([a.agent for a in spec.arms.values()]), spec.task.family)
    except ValueError:  # a spec stored before this schema (free split names) no longer validates
        uses = unack = 0
    return ExperimentDetail(
        **record.model_dump(),
        test_split_uses=uses,
        test_split_unacknowledged=unack,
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
