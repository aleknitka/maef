"""`maef experiment results`: the runs of an experiment as one table (U.6).

One row per run (every attempt of every slot that has a run), from stored data only, in a fixed order: arms in
spec order, then seed, noise, repeat, attempt. The columns are fixed too (`COLUMNS`, then one `factor_<name>` per
factor of a factorial design, then one column per metric (`metric_column`), then `metric_versions`, tokens, cost and
times; see `columns`).

Metric values follow the report's rule: a run's value is its stored score at the registry's latest version of the
metric, or the posted value for an external metric; anything else is empty. `metric_versions` is a JSON object
{metric: version} (null for an external metric) so a table says which version each number is from.

`counted` is true for the rows the report's statistics use: the latest attempt of a slot, not abandoned, ended as
the agent's own outcome (`ending_class` = `agent`). A reader recomputes the report's effect from the `counted` rows
alone (see `maef_api.analysis.paired_effect`).
"""

import csv
import io
import json
import logging
import math
from collections.abc import Iterable
from typing import Any

import yaml

from ..endings import ending_of, is_loss, reason_base
from ..ledger import Ledger
from ..scoring import resolve_name
from ..scoring import service as scoring_service
from ..variants import split_ref
from . import service
from .report import TERMINAL, _latest
from .spec import ExperimentSpec

HEAD = ("experiment_id", "run_id", "arm", "agent", "variant")
MIDDLE = (
    "task_family",
    "seed",
    "noise",
    "split",
    "repeat",
    "attempt",
    "status",
    "ending",
    "ending_class",
    "counted",
)
TAIL = (
    "metric_versions",
    "tokens_in",
    "tokens_out",
    "tokens_cache_read",
    "tokens_cache_write",
    "reported_cost_usd",
    "started_at",
    "finished_at",
)
FORMATS = ("csv", "jsonl", "json")


def metric_column(metric: str) -> str:
    """The column of a metric: its name, or `metric:<name>` when the name is one of the other columns (a metric
    called `cost_usd` or `seed`, say) or starts with `factor_`."""
    return f"metric:{metric}" if metric in {*HEAD, *MIDDLE, *TAIL} or metric.startswith("factor_") else metric


def columns(factors: Iterable[str], metrics: Iterable[str]) -> list[str]:
    return [*HEAD, *(f"factor_{f}" for f in factors), *MIDDLE, *(metric_column(m) for m in metrics), *TAIL]


def _finite(x: Any) -> float | None:
    return float(x) if x is not None and math.isfinite(float(x)) else None


def build_table(ledger: Ledger, artifacts, experiment_id: str, *, runs=None) -> dict[str, Any]:
    """{"columns": [...], "rows": [{column: value}, ...]} for the experiment. Scores the finished runs that lack a
    stored score first, guarded like the report's. Raises `service.ExperimentError` (404) for an unknown one."""
    record = service.get(ledger, experiment_id)
    spec = ExperimentSpec.model_validate(yaml.safe_load(service.spec_text(ledger, experiment_id)))
    facts = {f["run_id"]: f for f in ledger.experiment_run_facts(experiment_id)}
    metrics = list(spec.metrics)
    defs = {m: d for m in metrics if (d := resolve_name(m)) is not None}
    cells = spec.factorial_cells()
    factors = list(spec.factors) if cells and spec.factors else []
    if facts and defs:
        profiles = service._profiles_or_none(ledger, runs, experiment_id) if runs is not None else None
        pricing = scoring_service.Pricing(runs, {experiment_id: profiles} if profiles is not None else {})
        counted_ids = [
            r["run_id"]
            for r in facts.values()
            if r["status"] in TERMINAL and not is_loss(ending_of(r["terminal_reason"]))
        ]
        try:
            scoring_service.ensure_scored(ledger, artifacts, pricing, counted_ids, [d.name for d in defs.values()])
        except Exception as exc:  # noqa: BLE001  # a table from whatever rows exist, as the report does
            logging.getLogger("maef.scoring").warning("scoring for the results failed: %s", type(exc).__name__)
    stored = ledger.scores_for_runs(list(facts), sorted({d.name for d in defs.values()})) if defs else {}
    external = {(s["run_id"], s["metric"]): s["value"] for s in ledger.experiment_scores(experiment_id)}

    slots = ledger.experiment_slots(experiment_id)
    latest = {id(s) for s in _latest(slots)}
    order = {arm: i for i, arm in enumerate(spec.arms)}
    cells_order = {arm: i for i, arm in enumerate(cells)}
    base_agent = split_ref(spec.base)[0] if spec.base else None

    def sort_key(s):
        return (order.get(s.arm, cells_order.get(s.arm, 0)), s.arm, s.seed, s.noise, s.repeat, s.attempt)

    cols = columns(factors, metrics)
    rows: list[dict[str, Any]] = []
    for s in sorted((s for s in slots if s.run_id is not None), key=sort_key):
        fact = facts.get(s.run_id) or {}
        if s.arm in spec.arms:
            agent, variant = split_ref(spec.arms[s.arm].agent)
        else:
            agent, variant = base_agent, None
        reason = fact.get("terminal_reason")
        row: dict[str, Any] = {
            "experiment_id": record.id,
            "run_id": s.run_id,
            "arm": s.arm,
            "agent": agent,
            "variant": variant,
            "task_family": spec.task.family,
            "seed": s.seed,
            "noise": s.noise,
            "split": s.split or spec.split_of(s.seed),
            "repeat": s.repeat,
            "attempt": s.attempt,
            "status": s.run_status,
            "ending": reason_base(reason) if reason else None,
            "ending_class": s.ending,
            "counted": bool(
                id(s) in latest and s.state != "abandoned" and s.run_status in TERMINAL and s.ending == "agent"
            ),
        }
        for f in factors:
            row[f"factor_{f}"] = cells.get(s.arm, {}).get(f)
        versions: dict[str, int | None] = {}
        for m in metrics:
            if m in defs:
                got = stored.get((s.run_id, defs[m].name))
                ok = got is not None and got["version"] == defs[m].version
                row[metric_column(m)] = _finite(got["value"]) if ok else None
                versions[m] = defs[m].version
            else:
                row[metric_column(m)] = _finite(external.get((s.run_id, m)))
                versions[m] = None
        tokens = fact.get("tokens") or {}
        row.update(
            metric_versions=json.dumps(versions, sort_keys=True, separators=(",", ":")),
            tokens_in=tokens.get("input"),
            tokens_out=tokens.get("output"),
            tokens_cache_read=tokens.get("cache_read"),
            tokens_cache_write=tokens.get("cache_write"),
            reported_cost_usd=fact.get("reported_cost"),
            started_at=fact.get("created_at"),
            finished_at=fact.get("finished_at"),
        )
        rows.append({c: row.get(c) for c in cols})
    return {"columns": cols, "rows": rows}


# --- rendering (also used by the CLI) ---


def to_csv(table: dict[str, Any]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(table["columns"])
    for row in table["rows"]:
        writer.writerow([_cell(row[c]) for c in table["columns"]])
    return out.getvalue()


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    return str(value)


def to_jsonl(table: dict[str, Any]) -> str:
    return "".join(
        json.dumps({c: row[c] for c in table["columns"]}, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        + "\n"
        for row in table["rows"]
    )


def render(table: dict[str, Any], fmt: str) -> str:
    if fmt == "csv":
        return to_csv(table)
    if fmt == "jsonl":
        return to_jsonl(table)
    return json.dumps(table, ensure_ascii=False, allow_nan=False) + "\n"
