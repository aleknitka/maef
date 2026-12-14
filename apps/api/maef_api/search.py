"""Index search over runs and experiments (maef#453): the filters and the parameterised SQL they become.

Semantics (documented in CONTRACTS.md):
- agent: the base agent id matches runs of any variant; `agent@variant` matches that variant exactly.
- model: the model profile id the run was pinned to, OR a served model id the provider reported (2.2 `served_values`).
- family: the task family of the experiment a run belongs to (runs outside an experiment have none).
- metric: for experiments, the spec lists it; for runs, the run has a stored score (or an external one) for it.
- since / until: the creation time, in UTC, whole days: `since` is the start of that day, `until` the end of it.
- ending: `agent`, `infrastructure` or `configuration`, or a terminal reason (its base also matches `reason:detail`).
Every value reaches SQL as a bound parameter; the only text built into a statement is fixed here.
"""

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from .endings import AGENT_REASONS, CONFIGURATION_REASONS

ENDINGS = ("agent", "infrastructure", "configuration")


def day_start(day: date) -> str:
    """The first instant of `day` (UTC) in the ledger's timestamp format (`created_at` text compares in time order)."""
    return datetime.combine(day, time.min, tzinfo=UTC).isoformat(timespec="milliseconds")


def day_after(day: date) -> str:
    """The first instant after `day` (UTC): `until` is inclusive of its whole day, so it filters `< day_after`."""
    return day_start(day + timedelta(days=1))


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class Filters:
    agent: str | None = None
    model: str | None = None
    family: str | None = None
    metric: str | None = None
    since: date | None = None
    until: date | None = None
    arm: str | None = None  # runs only
    ending: str | None = None  # runs only
    experiment: str | None = None  # runs only


def _reason_clause(column: str, bases: list[str]) -> tuple[str, list]:
    """`column` is one of `bases` or starts with `base:`; substr, not LIKE, so a `_` needs no escaping."""
    parts, params = [], []
    for base in bases:
        parts.append(f"({column} = ? OR substr({column}, 1, ?) = ?)")
        params += [base, len(base) + 1, base + ":"]
    return "(" + " OR ".join(parts) + ")", params


def _ending_clause(column: str, ending: str) -> tuple[str, list]:
    if ending == "agent":
        return _reason_clause(column, sorted(AGENT_REASONS))
    if ending == "configuration":
        return _reason_clause(column, sorted(CONFIGURATION_REASONS))
    if ending == "infrastructure":  # any other reason: an unmapped one is a loss (see endings.ending_of)
        known, params = _reason_clause(column, sorted(AGENT_REASONS | CONFIGURATION_REASONS))
        return f"({column} IS NOT NULL AND NOT {known})", params
    return _reason_clause(column, [ending])


def run_where(f: Filters, alias: str = "r") -> tuple[str, list]:
    """A WHERE clause (possibly empty) over `runs AS alias`, and its parameters."""
    a = alias
    where: list[str] = []
    params: list = []
    if f.agent:
        base, _, variant = f.agent.partition("@")
        if variant:
            where.append(f"{a}.agent_id = ? AND {a}.variant = ?")
            params += [base, variant]
        else:
            where.append(f"{a}.agent_id = ?")
            params.append(base)
    if f.model:
        where.append(f"({a}.model_profile = ? OR {a}.served_values LIKE ? ESCAPE '\\')")
        params += [f.model, f'%"model_id": {_like_escape(json.dumps(f.model))}%']
    if f.family:
        where.append(f"{a}.experiment_id IN (SELECT id FROM experiments WHERE family = ?)")  # noqa: S608 (alias is a fixed literal; values are bound)
        params.append(f.family)
    if f.metric:
        where.append(
            f"(EXISTS (SELECT 1 FROM run_scores s WHERE s.run_id = {a}.id AND s.metric = ? AND s.value IS NOT NULL)"  # noqa: S608 (alias is a fixed literal; values are bound)
            f" OR EXISTS (SELECT 1 FROM experiment_scores x WHERE x.run_id = {a}.id AND x.metric = ?))"
        )
        params += [f.metric, f.metric]
    if f.since:
        where.append(f"{a}.created_at >= ?")
        params.append(day_start(f.since))
    if f.until:
        where.append(f"{a}.created_at < ?")
        params.append(day_after(f.until))
    if f.arm:
        where.append(f"{a}.experiment_arm = ?")
        params.append(f.arm)
    if f.experiment:
        where.append(f"{a}.experiment_id = ?")
        params.append(f.experiment)
    if f.ending:
        clause, more = _ending_clause(f"{a}.terminal_reason", f.ending)
        where.append(clause)
        params += more
    return (" WHERE " + " AND ".join(where) if where else ""), params


def experiment_where(f: Filters, alias: str = "e") -> tuple[str, list]:
    """A WHERE clause over `experiments AS alias`. agent/metric come from `experiment_index`; model is the index
    (the arms' profile ids) or any linked run that used it (profile id or served model id)."""
    a = alias
    where: list[str] = []
    params: list = []
    if f.agent:
        where.append(f"{a}.id IN (SELECT experiment_id FROM experiment_index WHERE kind = 'agent' AND value = ?)")  # noqa: S608 (alias is a fixed literal; values are bound)
        params.append(f.agent)
    if f.model:
        where.append(
            f"({a}.id IN (SELECT experiment_id FROM experiment_index WHERE kind = 'model' AND value = ?)"  # noqa: S608 (alias is a fixed literal; values are bound)
            f" OR {a}.id IN (SELECT experiment_id FROM runs WHERE experiment_id IS NOT NULL"
            " AND (model_profile = ? OR served_values LIKE ? ESCAPE '\\')))"
        )
        params += [f.model, f.model, f'%"model_id": {_like_escape(json.dumps(f.model))}%']
    if f.family:
        where.append(f"{a}.family = ?")
        params.append(f.family)
    if f.metric:
        where.append(f"{a}.id IN (SELECT experiment_id FROM experiment_index WHERE kind = 'metric' AND value = ?)")  # noqa: S608 (alias is a fixed literal; values are bound)
        params.append(f.metric)
    if f.since:
        where.append(f"{a}.created_at >= ?")
        params.append(day_start(f.since))
    if f.until:
        where.append(f"{a}.created_at < ?")
        params.append(day_after(f.until))
    return (" WHERE " + " AND ".join(where) if where else ""), params
