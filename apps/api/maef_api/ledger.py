"""Run ledger: the only module that contains SQL, with two adapters behind one interface.

`Ledger(target)` picks the adapter from `target`: a filesystem path opens SQLite (_sql_sqlite.py,
migrations versioned with PRAGMA user_version), a `postgresql://` URL opens PostgreSQL
(_sql_postgres.py, psycopg 3, optional extra). Queries are written once with `?` placeholders; the
adapter supplies what differs (locking, JSON, time math, migrations). Usage is stored as integer
tokens, never REAL. run_events and audit_log are append-only: triggers reject UPDATE and DELETE on
both backends, and no code path issues either.

Token budget admission (ADR-0004): reserve before a run starts, settle or release when it
ends. Budgets are metered in tokens (input + output as reported by the provider), which is
provider-neutral and exact. Fails closed on a dirty or unknown git state.
"""

import builtins  # `list` is shadowed by Ledger.list in annotations
import hashlib
import json
import logging
import re
import secrets
import uuid
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._sql_sqlite import MIGRATIONS, SqliteDialect, _split  # noqa: F401  (re-exported: SQLite history + splitter)
from .artifacts import (
    MAX_RUN_ARTIFACT_BYTES,
    MAX_RUN_ARTIFACTS,
    ArtifactRef,
    ArtifactRejected,
)
from .definitions import PinnedDefinition
from .endings import ending_of, is_loss
from .leases import DecisionTask, FencingError, Lease, SequenceGap, TaskPayload
from .models import (
    EXPERIMENT_STATUSES,
    Budget,
    ExecutionEvent,
    ExperimentRecord,
    ExperimentSlot,
    RunDetail,
    RunRecord,
    SlotKey,
)
from .search import Filters, experiment_where, run_where
from .served import served_summary

if TYPE_CHECKING:  # experiments.spec imports runs, which imports this module
    from .experiments.spec import ExperimentSpec, PlannedRun
    from .scoring.registry import ScoreRow

TERMINAL = ("succeeded", "failed", "cancelled")
# Statuses a worker may move a run to through report(); terminal states only via finish().
WORKER_STATUSES = ("running",)
# Event types only the ledger itself may write.
RESERVED_PREFIXES = ("task.", "lease.", "artifact.", "cancel.", "budget.")


class UnknownRun(Exception):
    pass


class AlreadyTerminal(Exception):
    """The run has already finished; there is nothing left to cancel."""


class UnknownExperiment(Exception):
    pass


@dataclass
class Spend:
    """What an experiment's linked runs have cost so far and what the unsettled ones may still cost.

    `spent_usd` sums, per run, the `cost_usd` the provider reported if any usage event of that run carried one,
    else the priced tokens (the caller's `price`; no price means 0). `reserved_by_arm` holds the reserved
    tokens of linked runs that are not settled yet; their total is `reserved_tokens_in_flight`."""

    spent_usd: float = 0.0
    reserved_tokens_in_flight: int = 0
    reserved_by_arm: dict[str, int] = field(default_factory=dict)
    tokens_by_arm: dict[str, dict[str, int]] = field(default_factory=dict)
    reported_runs: int = 0  # runs whose cost came from the provider's report
    judge_usd: float = 0.0  # the judge's cost over the runs' `bench` grades (maef#586); already part of spent_usd


class AdmissionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def worst_case_tokens(budget: Budget, max_output_tokens: int, prompt_bytes: int) -> int:
    """Upper bound on tokens used. One byte is at least one token's worth of input, so bytes
    bound tokens. Turn n re-sends the prompt plus every earlier turn's worst-case output."""
    turns = budget.max_turns
    return turns * prompt_bytes + max_output_tokens * turns * (turns - 1) // 2 + turns * max_output_tokens


def _record(d, row) -> dict:
    record = {
        **dict(row),
        "dirty": bool(row["dirty"]),
        "cancel_requested": bool(row["cancel_requested"]),
        "effective_budget": d.load_json(row["effective_budget"]),
        "served_consistent": None if row["served_consistent"] is None else bool(row["served_consistent"]),
        "served_values": json.loads(row["served_values"]) if row["served_values"] else None,
    }
    experiment_id = record.pop("experiment_id", None)
    parts = {k: record.pop(f"experiment_{k}", None) for k in ("arm", "seed", "noise", "repeat", "attempt")}
    record["experiment"] = {"id": experiment_id, **parts} if experiment_id is not None else None
    record.pop("task", None)  # the stored task carries the pinned definition; never listed
    record.pop("ord", None)  # Postgres insertion-order column
    record.pop("model_profile", None)  # index column for search, not part of the record
    return record


def _index_experiment(
    conn, experiment_id: str, *, agents: Iterable[str], metrics: Iterable[str], models: Iterable[str]
) -> None:
    """Rows of `experiment_index` for the search filters: each arm's agent ref and its base id, the spec's
    metrics and the arms' model profile ids. Idempotent."""
    rows = set()
    for ref in agents:
        rows |= {("agent", ref), ("agent", ref.partition("@")[0])}
    rows |= {("metric", m) for m in metrics} | {("model", m) for m in models}
    for kind, value in sorted(rows):
        conn.execute(
            "INSERT INTO experiment_index (experiment_id, kind, value) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (experiment_id, kind, value),
        )


CLOSED_EXPERIMENT = ("finished", "stopped")
_EXPERIMENT_COLUMNS = (
    "id, spec_id, question, spec_digest, git_rev, created_by, created_at, status, stop_reason, "
    "shuffle_seed, ceiling_usd, arms"
)
_SLOT_COUNT_SQL = (
    "SELECT s.experiment_id, s.arm, s.seed, s.noise, s.repeat_no, s.attempt, s.state, "
    "r.status AS run_status, r.terminal_reason "
    "FROM experiment_slots s LEFT JOIN runs r ON r.id = s.run_id"
)


def _describe(key: SlotKey) -> str:
    return f"{key.experiment_id}/{key.arm}/seed={key.seed}/noise={key.noise}/repeat={key.repeat}"


def _latest_slot(d, conn, key: SlotKey, *, join_run: bool = False):
    """The newest attempt of a slot, or None. Not row-locked: admission serialises on the experiments row.
    `join_run` adds run_status/terminal_reason."""
    cols = "s.*, r.status AS run_status, r.terminal_reason" if join_run else "s.*"
    join = "LEFT JOIN runs r ON r.id = s.run_id" if join_run else ""
    return conn.execute(
        f"SELECT {cols} FROM experiment_slots s {join} WHERE s.experiment_id=? AND s.arm=? AND s.seed=? "
        "AND s.noise=? AND s.repeat_no=? ORDER BY s.attempt DESC LIMIT 1",
        (key.experiment_id, key.arm, key.seed, key.noise, key.repeat),
    ).fetchone()


def _check_slot(d, conn, slot: SlotKey, pinned: PinnedDefinition) -> int:
    """Validate that `pinned` may fill `slot` (inside the admission transaction); returns the attempt number."""
    exp = conn.execute("SELECT status, arms FROM experiments WHERE id=?" + d.row_lock, (slot.experiment_id,)).fetchone()
    if exp is None:
        raise AdmissionError("slot_unknown", f"Unknown experiment: {slot.experiment_id}")
    if exp["status"] in CLOSED_EXPERIMENT:
        raise AdmissionError("experiment_closed", f"Experiment {slot.experiment_id} is {exp['status']}.")
    latest = _latest_slot(d, conn, slot)
    if latest is None:
        raise AdmissionError("slot_unknown", f"Unknown slot: {_describe(slot)}")
    if latest["state"] != "planned" or latest["run_id"] is not None:
        raise AdmissionError("slot_taken", f"Slot {_describe(slot)} is already {latest['state']}.")
    expected = d.load_json(exp["arms"]).get(slot.arm, {}).get("agent")
    actual = pinned.agent.id + (f"@{pinned.variant}" if pinned.variant else "")
    if actual != expected:
        raise AdmissionError(
            "slot_arm_mismatch", f"Arm {slot.arm} runs {expected}, not {actual} (slot {_describe(slot)})."
        )
    return latest["attempt"]


def _link_slot(conn, slot: SlotKey, attempt: int, run_id: str) -> None:
    """Point the slot at the run and copy the slot onto the run row. The run row exists already."""
    where = "experiment_id=? AND arm=? AND seed=? AND noise=? AND repeat_no=? AND attempt=?"
    key = (slot.experiment_id, slot.arm, slot.seed, slot.noise, slot.repeat, attempt)
    changed = conn.execute(
        f"UPDATE experiment_slots SET run_id=?, state='submitted' WHERE {where} AND state='planned' AND run_id IS NULL",
        (run_id, *key),
    )
    if changed.rowcount != 1:  # unreachable while the experiment row is locked; fail closed regardless
        raise AdmissionError("slot_taken", f"Slot {slot.arm} was taken concurrently.")
    conn.execute(
        "UPDATE runs SET experiment_id=?, experiment_arm=?, experiment_seed=?, experiment_noise=?, "
        "experiment_repeat=?, experiment_attempt=? WHERE id=?",
        (slot.experiment_id, slot.arm, slot.seed, slot.noise, slot.repeat, attempt, run_id),
    )


def _experiment_record(d, row, slot_rows) -> ExperimentRecord:
    """Counts are per slot, by its newest attempt. Outcome buckets count submitted slots only."""
    latest: dict[tuple, Any] = {}
    for s in slot_rows:
        k = (s["arm"], s["seed"], s["noise"], s["repeat_no"])
        if k not in latest or s["attempt"] > latest[k]["attempt"]:
            latest[k] = s
    counts = dict.fromkeys(
        (
            "planned",
            "submitted",
            "abandoned",
            "succeeded",
            "failed",
            "cancelled",
            "infrastructure_loss",
            "in_flight",
        ),
        0,
    )
    for s in latest.values():
        counts[s["state"]] += 1
        status = s["run_status"]
        if s["state"] != "submitted" or status is None:
            continue  # an abandoned slot's run is not an outcome: it counts as abandoned only
        if status not in TERMINAL:
            counts["in_flight"] += 1
        elif is_loss(ending_of(s["terminal_reason"])):
            counts["infrastructure_loss"] += 1
        else:
            counts[status] += 1
    return ExperimentRecord.model_validate({**dict(row), "arms": d.load_json(row["arms"]), "counts": counts})


def _lock_run(d, conn, run_id: str) -> None:
    """Serialise writers of one run's events and artifacts (a no-op on SQLite, where BEGIN IMMEDIATE does it)."""
    if d.row_lock:
        conn.execute("SELECT 1 FROM runs WHERE id=?" + d.row_lock, (run_id,))


_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _note_manifest(conn, run_id: str, type_: str, payload: dict | None) -> None:
    """Copy a recorded manifest's digest onto the run row. The first well-formed one wins; later or
    malformed ones change nothing (the event itself is still appended)."""
    if type_ != "manifest.recorded":
        return
    digest = (payload or {}).get("digest")
    if isinstance(digest, str) and _SHA256_HEX.fullmatch(digest):
        conn.execute("UPDATE runs SET manifest_digest=? WHERE id=? AND manifest_digest IS NULL", (digest, run_id))


def _append(d, conn, run_id: str, type_: str, payload: dict | None = None) -> None:
    """Append inside the caller's transaction; seq is gapless and unique per run (the run row is locked)."""
    _lock_run(d, conn, run_id)
    _note_manifest(conn, run_id, type_, payload)
    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM run_events WHERE run_id=?", (run_id,)).fetchone()[
        "n"
    ]
    conn.execute(
        f"INSERT INTO run_events (run_id, seq, type, ts, payload) VALUES (?, ?, ?, ?, {d.jsonp})",
        (run_id, seq, type_, now(), d.dump_json(payload or {})),
    )


def is_postgres_url(target) -> bool:
    return str(target).startswith(("postgresql://", "postgres://"))


class Ledger:
    """`Ledger(target)` / `Ledger.open(target)`: `target` is a SQLite path or a postgresql:// URL."""

    def __init__(self, target: Path | str):
        if is_postgres_url(target):
            # lazy import: SQLite-only installs do not need psycopg
            from ._sql_postgres import PostgresDialect

            self.d = PostgresDialect(str(target))
        else:
            self.d = SqliteDialect(target)
        self.path = self.d.path  # None on Postgres
        self.url = self.d.url
        self.backend = self.d.name
        self.database_error = self.d.database_error  # what the driver raises on a constraint or trigger failure
        # Called with the run id after a run's terminal state is committed (see `_notify_terminal`).
        self.on_terminal: Callable[[str], None] | None = None
        with self.connect() as conn:
            self.d.migrate(conn)
        self._backfill_experiment_index()

    def _backfill_experiment_index(self) -> None:
        """Index experiments stored before the search columns existed (family IS NULL): family and metrics from
        the spec text, agents from `arms`, models from the profile ids of their linked runs. Idempotent; the arms'
        profile ids of an old experiment that never ran are not recoverable from the ledger, so it has no model."""
        import yaml

        with self.connect() as conn:
            old = conn.execute("SELECT id, spec_yaml, arms FROM experiments WHERE family IS NULL").fetchall()
        if not old:
            return
        with self._transaction() as conn:
            for row in old:
                try:
                    spec = yaml.safe_load(row["spec_yaml"]) or {}
                    family = str(spec["task"]["family"])
                    metrics = [str(m) for m in spec.get("metrics") or []]
                except (yaml.YAMLError, KeyError, TypeError, AttributeError):
                    family, metrics = "", []  # unreadable spec: indexed as having no family or metrics
                arms = self.d.load_json(row["arms"]) if isinstance(row["arms"], str) else row["arms"]
                models = [
                    r["model_profile"]
                    for r in conn.execute(
                        "SELECT DISTINCT model_profile FROM runs WHERE experiment_id=? AND model_profile IS NOT NULL",
                        (row["id"],),
                    )
                ]
                conn.execute("UPDATE experiments SET family=? WHERE id=?", (family, row["id"]))
                _index_experiment(
                    conn, row["id"], agents=[a["agent"] for a in arms.values()], metrics=metrics, models=models
                )

    @classmethod
    def open(cls, target: Path | str) -> "Ledger":
        return cls(target)

    def connect(self):
        """A fresh connection per use (connections must not cross threads). Rows support row["col"]."""
        return self.d.connect()

    @contextmanager
    def _transaction(self):
        """One write transaction: BEGIN IMMEDIATE on SQLite; BEGIN plus row locks on Postgres."""
        with self.connect() as conn:
            self.d.begin(conn)
            try:
                yield conn
            except BaseException:
                self.d.rollback(conn)
                raise
            self.d.commit(conn)

    def ensure_account(self, account_id: str, limit_tokens: int) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO budget_accounts (id, limit_tokens) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET limit_tokens=excluded.limit_tokens",
                (account_id, limit_tokens),
            )

    def reset_account(self, account_id: str, *, force: bool = False, principal: str = "local-cli") -> int:
        """Start a new budget period: zero `spent_tokens` and write an audit row. Refuses while runs hold a
        reservation unless `force` (their later settlement still charges the new period). Returns the cleared spend."""
        with self._transaction() as conn:
            acct = conn.execute("SELECT * FROM budget_accounts WHERE id=?" + self.d.row_lock, (account_id,)).fetchone()
            if acct is None:
                raise AdmissionError("no_account", f"Unknown budget account: {account_id}")
            if acct["reserved_tokens"] > 0 and not force:
                raise AdmissionError(
                    "reserved",
                    f"{acct['reserved_tokens']} tokens are reserved by open runs; use --force to reset anyway.",
                )
            conn.execute("UPDATE budget_accounts SET spent_tokens=0 WHERE id=?", (account_id,))
            conn.execute(
                "INSERT INTO audit_log (ts, principal, action, target, outcome, client) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    now(),
                    principal,
                    "account.reset",
                    f"account:{account_id}",
                    f"ok cleared={acct['spent_tokens']} reserved={acct['reserved_tokens']} force={int(force)}",
                    "local",
                ),
            )
            return int(acct["spent_tokens"])

    def account(self, account_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM budget_accounts WHERE id=?", (account_id,)).fetchone()
        return dict(row) if row else None

    def list(
        self, filters: Filters | None = None, *, limit: int | None = None, offset: int = 0
    ) -> builtins.list[RunRecord]:
        """Newest first (created_at, then id). `filters` narrow it in SQL (see search.py); `limit` and `offset`
        page it. Without them: every run."""
        where, params = run_where(filters or Filters(), "r")
        sql = f"SELECT r.* FROM runs r{where} ORDER BY r.created_at DESC, r.id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = [*params, limit, offset]
        elif offset:
            sql += " LIMIT -1 OFFSET ?" if self.backend == "sqlite" else " OFFSET ?"
            params = [*params, offset]
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [RunRecord.model_validate(_record(self.d, r)) for r in rows]

    def get(self, run_id: str) -> RunDetail | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            events = [
                {**dict(e), "payload": self.d.load_json(e["payload"])}
                for e in conn.execute("SELECT * FROM run_events WHERE run_id=? ORDER BY seq", (run_id,))
            ]
        return RunDetail.model_validate({**_record(self.d, row), "events": events})

    def run_task(self, run_id: str) -> TaskPayload | None:
        """The task stored at admission (the pinned definition, instruction and budget), or None when the run is
        unknown or has none (a legacy run). Never carries credentials."""
        with self.connect() as conn:
            row = conn.execute("SELECT task FROM runs WHERE id=?", (run_id,)).fetchone()
        return TaskPayload.model_validate_json(row["task"]) if row and row["task"] else None

    def status(self, run_id: str) -> str | None:
        """The run's status, or None for an unknown run. Cheap: one indexed read."""
        with self.connect() as conn:
            row = conn.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
        return row["status"] if row else None

    def is_terminal(self, run_id: str) -> bool:
        return self.status(run_id) in TERMINAL

    def events_after(self, run_id: str, after_seq: int, limit: int = 500) -> builtins.list[ExecutionEvent]:
        """Events with seq > after_seq, oldest first (seq is gapless, so this is a resumable cursor)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT run_id, seq, type, ts, payload FROM run_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                (run_id, after_seq, limit),
            ).fetchall()
        return [ExecutionEvent(**{**dict(r), "payload": self.d.load_json(r["payload"])}) for r in rows]

    def request_cancel(self, run_id: str) -> str:
        """Ask a run to stop. Returns "cancelled" (it was queued and is now settled with 0 tokens) or
        "requested" (a worker holds it; it learns on its next heartbeat or report). Idempotent while
        the run is live. Raises UnknownRun, or AlreadyTerminal once the run has finished."""
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT status, cancel_requested FROM runs WHERE id=?" + self.d.row_lock,
                (run_id,),
            ).fetchone()
            if row is None:
                raise UnknownRun(run_id)
            if row["status"] in TERMINAL:
                raise AlreadyTerminal(run_id)
            if row["status"] == "admitted":
                conn.execute("UPDATE runs SET cancel_requested=1 WHERE id=?", (run_id,))
                _append(self.d, conn, run_id, "cancel.requested", {})
                _settle(self.d, conn, run_id, 0, "cancelled", "cancelled_by_user")
                outcome = "cancelled"
            else:
                if not row["cancel_requested"]:
                    conn.execute("UPDATE runs SET cancel_requested=1 WHERE id=?", (run_id,))
                    _append(self.d, conn, run_id, "cancel.requested", {})
                outcome = "requested"
        if outcome == "cancelled":
            self._notify_terminal(run_id)
        return outcome

    def _notify_terminal(self, run_id: str) -> None:
        """Tell `on_terminal` (if set) that the run is settled. Called only after the settling transaction has
        committed; whatever the hook does, it cannot change or fail the settle (every exception is logged)."""
        hook = self.on_terminal
        if hook is None:
            return
        try:
            hook(run_id)
        except Exception as exc:  # noqa: BLE001  # a hook must never fail the settle
            logging.getLogger("maef.ledger").warning("terminal hook failed for %s: %s", run_id, type(exc).__name__)

    def admit(
        self,
        pinned: PinnedDefinition,
        budget: Budget,
        *,
        prompt_bytes: int,
        instruction: str,
        account_id: str = "default",
        allow_dirty: bool = False,
        slot: SlotKey | None = None,
    ) -> str:
        """Reserve tokens and create the run in one transaction. Returns the run id. With `slot`, the run
        also fills that experiment slot in the same transaction; a refused slot keeps nothing."""
        if pinned.dirty and not allow_dirty:
            raise AdmissionError("dirty", "Agent directory has uncommitted changes or unknown git state.")

        bound = worst_case_tokens(budget, pinned.profile.max_output_tokens, prompt_bytes)
        reserve = min(budget.max_tokens, bound)
        run_id = uuid.uuid4().hex
        task = TaskPayload(
            instruction=instruction, budget=budget, reserved_tokens=reserve, pinned=pinned
        ).model_dump_json()

        with self._transaction() as conn:
            attempt = _check_slot(self.d, conn, slot, pinned) if slot else None
            account = conn.execute(
                "SELECT * FROM budget_accounts WHERE id=?" + self.d.row_lock,
                (account_id,),
            ).fetchone()
            if account is None:
                raise AdmissionError("no_account", f"Unknown budget account: {account_id}")
            free = account["limit_tokens"] - account["reserved_tokens"] - account["spent_tokens"]
            if reserve > free:
                raise AdmissionError("insufficient_budget", f"Needs {reserve} tokens, {free} available.")
            conn.execute(
                "UPDATE budget_accounts SET reserved_tokens = reserved_tokens + ? WHERE id=?", (reserve, account_id)
            )
            conn.execute(
                "INSERT INTO runs (id, status, account_id, agent_id, git_rev, dirty, "
                "definition_digest, profile_digest, "
                f"effective_budget, reserved_tokens, created_at, task, variant, model_profile) "
                f"VALUES (?, 'admitted', ?, ?, ?, ?, ?, ?, {self.d.jsonp}, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    account_id,
                    pinned.agent.id,
                    pinned.git_rev,
                    int(pinned.dirty),
                    pinned.definition_digest,
                    pinned.profile_digest,
                    budget.model_dump_json(),
                    reserve,
                    now(),
                    task,
                    pinned.variant,
                    pinned.profile.id,
                ),
            )
            conn.execute(
                "INSERT INTO reservations (run_id, account_id, reserved_tokens) VALUES (?, ?, ?)",
                (run_id, account_id, reserve),
            )
            created = {"agent_id": pinned.agent.id, "dirty_allowed": pinned.dirty and allow_dirty}
            if slot and attempt is not None:
                _link_slot(conn, slot, attempt, run_id)
                created["experiment"] = {**slot.model_dump(), "attempt": attempt}
            _append(self.d, conn, run_id, "task.created", created)
            _append(self.d, conn, run_id, "task.admitted", {"reserved_tokens": reserve, "worst_case_tokens": bound})
        return run_id

    # --- experiments (phase 3.2): the stored plan and the slots runs fill ---

    def create_experiment(
        self,
        spec: "ExperimentSpec",
        spec_yaml: bytes,
        *,
        arms: dict,
        planned: "builtins.list[PlannedRun]",
        git_rev: str | None,
        created_by: str,
        shuffle_seed: int | None = None,
        test_use: dict | None = None,
        model_profiles: "Sequence[str]" = (),
    ) -> str:
        """Store an experiment and one attempt-1 slot per planned run in one transaction. `arms` maps each
        arm to {agent, fingerprint, definition_digest, profile_digest}. `test_use` ({agents, family, seed_count,
        why, principal, client}) records an acknowledged use of the test split and its audit row in the same
        transaction. `model_profiles` are the model profile ids its arms resolve to (searchable, see search.py).
        Returns the experiment id."""
        unknown = sorted({p.arm for p in planned} - set(arms))
        if unknown:
            raise ValueError(f"planned runs name arms missing from `arms`: {unknown}")
        experiment_id = f"{spec.id}-{uuid.uuid4().hex[:12]}"
        seed = secrets.randbits(31) if shuffle_seed is None else shuffle_seed
        stamp = now()
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO experiments (id, spec_id, question, spec_yaml, spec_digest, git_rev, created_by, "
                "created_at, status, stop_reason, shuffle_seed, ceiling_usd, arms, family) "
                f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', NULL, ?, ?, {self.d.jsonp}, ?)",
                (
                    experiment_id,
                    spec.id,
                    spec.question,
                    spec_yaml.decode("utf-8"),
                    hashlib.sha256(spec_yaml).hexdigest(),
                    git_rev,
                    created_by,
                    stamp,
                    seed,
                    spec.ceiling_usd,
                    self.d.dump_json(arms),
                    spec.task.family,
                ),
            )
            _index_experiment(
                conn,
                experiment_id,
                agents=[a["agent"] for a in arms.values()],
                metrics=spec.metrics,
                models=model_profiles,
            )
            for p in planned:
                conn.execute(
                    "INSERT INTO experiment_slots (experiment_id, arm, seed, noise, repeat_no, attempt, split, "
                    "state, run_id, created_at) VALUES (?, ?, ?, ?, ?, 1, ?, 'planned', NULL, ?)",
                    (experiment_id, p.arm, p.seed, p.noise, p.repeat, p.split, stamp),
                )
            if test_use is not None:
                flag = self.d.true_literal if test_use["acknowledged"] else self.d.false_literal
                conn.execute(
                    "INSERT INTO experiment_test_uses (experiment_id, agents, family, seed_count, why, acknowledged, "
                    f"principal, created_at) VALUES (?, ?, ?, ?, ?, {flag}, ?, ?)",
                    (
                        experiment_id,
                        test_use["agents"],
                        test_use["family"],
                        test_use["seed_count"],
                        test_use["why"],
                        test_use["principal"],
                        stamp,
                    ),
                )
                detail = (
                    f"{'' if test_use['acknowledged'] else 'unacknowledged '}"
                    f"agents={test_use['agents']} family={test_use['family']} seeds={test_use['seed_count']} "
                    f"why={test_use['why']}"
                )
                conn.execute(
                    "INSERT INTO audit_log (ts, principal, action, target, outcome, client) VALUES (?, ?, ?, ?, ?, ?)",
                    (stamp, test_use["principal"], "experiment.test_split_use", experiment_id, detail[:200],
                     test_use["client"][:100]),
                )  # fmt: skip
        return experiment_id

    def test_split_uses(self, agents: str, family: str) -> tuple[int, int]:
        """(all uses, unacknowledged uses) recorded for this agent set (sorted, comma-joined) and family."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT acknowledged FROM experiment_test_uses WHERE agents=? AND family=?", (agents, family)
            ).fetchall()
        return len(rows), sum(1 for r in rows if not r["acknowledged"])

    def get_experiment(self, experiment_id: str) -> ExperimentRecord | None:
        with self.connect() as conn:
            row = conn.execute(f"SELECT {_EXPERIMENT_COLUMNS} FROM experiments WHERE id=?", (experiment_id,)).fetchone()
            if row is None:
                return None
            slots = conn.execute(_SLOT_COUNT_SQL + " WHERE s.experiment_id=?", (experiment_id,)).fetchall()
        return _experiment_record(self.d, row, slots)

    def list_experiments(
        self, filters: Filters | None = None, *, limit: int | None = None, offset: int = 0
    ) -> builtins.list[ExperimentRecord]:
        """Newest first, without spec bytes. `filters` (agent, model, family, metric, since, until) narrow it in
        SQL; `limit` and `offset` page it. Without them: every experiment."""
        where, params = experiment_where(filters or Filters(), "e")
        columns = ", ".join(f"e.{c.strip()}" for c in _EXPERIMENT_COLUMNS.split(","))
        sql = f"SELECT {columns} FROM experiments e{where} ORDER BY e.created_at DESC, e.id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = [*params, limit, offset]
        elif offset:
            sql += " LIMIT -1 OFFSET ?" if self.backend == "sqlite" else " OFFSET ?"
            params = [*params, offset]
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            if filters is None and limit is None and not offset:
                slots = conn.execute(_SLOT_COUNT_SQL).fetchall()
            elif rows:
                marks = ", ".join("?" for _ in rows)
                slots = conn.execute(
                    _SLOT_COUNT_SQL + f" WHERE s.experiment_id IN ({marks})", [r["id"] for r in rows]
                ).fetchall()
            else:
                slots = []
        by_experiment: dict[str, builtins.list] = {}
        for s in slots:
            by_experiment.setdefault(s["experiment_id"], []).append(s)
        return [_experiment_record(self.d, r, by_experiment.get(r["id"], [])) for r in rows]

    def experiment_run_counts(self, experiment_ids: builtins.list[str]) -> dict[str, int]:
        """Runs linked to each experiment (any attempt). Experiments without runs are absent."""
        if not experiment_ids:
            return {}
        marks = ", ".join("?" for _ in experiment_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT experiment_id, COUNT(*) AS n FROM runs WHERE experiment_id IN ({marks}) "
                "GROUP BY experiment_id",
                experiment_ids,
            ).fetchall()
        return {r["experiment_id"]: int(r["n"]) for r in rows}

    def experiment_spec(self, experiment_id: str) -> bytes | None:
        """The spec exactly as it was submitted."""
        with self.connect() as conn:
            row = conn.execute("SELECT spec_yaml FROM experiments WHERE id=?", (experiment_id,)).fetchone()
        return row["spec_yaml"].encode("utf-8") if row else None

    def experiment_slots(self, experiment_id: str) -> builtins.list[ExperimentSlot]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT s.arm, s.seed, s.noise, s.repeat_no, s.attempt, s.split, s.state, s.run_id, "
                "r.status AS run_status, r.terminal_reason "
                "FROM experiment_slots s LEFT JOIN runs r ON r.id = s.run_id WHERE s.experiment_id=? "
                "ORDER BY s.seed, s.noise, s.repeat_no, s.arm, s.attempt",
                (experiment_id,),
            ).fetchall()
        return [
            ExperimentSlot(
                arm=r["arm"],
                seed=r["seed"],
                noise=r["noise"],
                repeat=r["repeat_no"],
                attempt=r["attempt"],
                split=r["split"],
                state=r["state"],
                run_id=r["run_id"],
                run_status=r["run_status"],
                ending=ending_of(r["terminal_reason"]),
            )
            for r in rows
        ]

    def set_experiment_status(self, experiment_id: str, status: str, stop_reason: str | None = None) -> None:
        """`finished` is terminal: moving out of it raises AdmissionError `experiment_finished`."""
        if status not in EXPERIMENT_STATUSES:
            raise ValueError(f"Invalid experiment status: {status}")
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT status FROM experiments WHERE id=?" + self.d.row_lock, (experiment_id,)
            ).fetchone()
            if row is None:
                raise UnknownExperiment(experiment_id)
            if row["status"] == "finished" and status != "finished":
                raise AdmissionError("experiment_finished", f"Experiment {experiment_id} is finished.")
            conn.execute(
                "UPDATE experiments SET status=?, stop_reason=? WHERE id=?", (status, stop_reason, experiment_id)
            )

    def add_attempt(self, key: SlotKey) -> int:
        """Add the next attempt of a slot. Allowed only when the latest attempt's run ended as an
        infrastructure or configuration loss (the result says nothing about the agent). Returns the new attempt
        number."""
        with self._transaction() as conn:
            exp = conn.execute(
                "SELECT status FROM experiments WHERE id=?" + self.d.row_lock, (key.experiment_id,)
            ).fetchone()
            if exp is None:
                raise AdmissionError("slot_unknown", f"Unknown experiment: {key.experiment_id}")
            if exp["status"] in CLOSED_EXPERIMENT:
                raise AdmissionError("experiment_closed", f"Experiment {key.experiment_id} is {exp['status']}.")
            latest = _latest_slot(self.d, conn, key, join_run=True)
            if latest is None:
                raise AdmissionError("slot_unknown", f"Unknown slot: {_describe(key)}")
            if latest["run_id"] is None or not is_loss(ending_of(latest["terminal_reason"])):
                raise AdmissionError(
                    "attempt_not_allowed",
                    f"Slot {_describe(key)} did not end as an infrastructure or configuration loss.",
                )
            attempt = latest["attempt"] + 1
            conn.execute(
                "INSERT INTO experiment_slots (experiment_id, arm, seed, noise, repeat_no, attempt, split, state, "
                "run_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'planned', NULL, ?)",
                (key.experiment_id, key.arm, key.seed, key.noise, key.repeat, attempt, latest["split"], now()),
            )
        return attempt

    def abandon_slot(self, key: SlotKey) -> None:
        """Mark the latest attempt abandoned. Refused while it is linked to a live run, or once finished."""
        with self._transaction() as conn:
            exp = conn.execute(
                "SELECT status FROM experiments WHERE id=?" + self.d.row_lock, (key.experiment_id,)
            ).fetchone()
            latest = _latest_slot(self.d, conn, key, join_run=True) if exp else None
            if latest is None:
                raise AdmissionError("slot_unknown", f"Unknown slot: {_describe(key)}")
            if exp["status"] == "finished":
                raise AdmissionError("experiment_finished", f"Experiment {key.experiment_id} is finished.")
            if latest["run_id"] is not None and latest["run_status"] not in TERMINAL:
                raise AdmissionError("slot_live", f"Slot {_describe(key)} is linked to a live run.")
            conn.execute(
                "UPDATE experiment_slots SET state='abandoned' WHERE experiment_id=? AND arm=? AND seed=? "
                "AND noise=? AND repeat_no=? AND attempt=?",
                (key.experiment_id, key.arm, key.seed, key.noise, key.repeat, latest["attempt"]),
            )

    def set_ceiling(self, experiment_id: str, usd: float | None) -> None:
        """Set or clear (None) the experiment's dollar ceiling. Allowed in any status; a finished
        experiment ignores it. The scheduler reads it at the start of each `run()`."""
        if usd is not None and not usd > 0:
            raise ValueError("ceiling_usd must be greater than 0")
        with self._transaction() as conn:
            row = conn.execute("SELECT 1 FROM experiments WHERE id=?" + self.d.row_lock, (experiment_id,)).fetchone()
            if row is None:
                raise UnknownExperiment(experiment_id)
            conn.execute("UPDATE experiments SET ceiling_usd=? WHERE id=?", (usd, experiment_id))

    def experiment_spend(
        self, experiment_id: str, price: Callable[[str, dict[str, int]], float] | None = None
    ) -> Spend:
        """Spend over every run linked to the experiment (any attempt, abandoned slots included). The SQL
        sums tokens and reported cost per run; `price(arm, tokens)` (tokens: input, output, cache_read,
        cache_write; input includes the cache parts) does the pricing, so the ledger holds no price table."""
        d = self.d
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM experiments WHERE id=?", (experiment_id,)).fetchone() is None:
                raise UnknownExperiment(experiment_id)
            rows = conn.execute(
                "SELECT s.arm AS arm, r.id AS run_id, rv.reserved_tokens AS reserved, "
                "CASE WHEN rv.settled_tokens IS NULL THEN 0 ELSE 1 END AS settled, "
                f"COALESCE(SUM({d.json_int('e.payload', 'input_tokens')}), 0) AS i, "
                f"COALESCE(SUM({d.json_int('e.payload', 'output_tokens')}), 0) AS o, "
                f"COALESCE(SUM({d.json_int('e.payload', 'cache_read_tokens')}), 0) AS cr, "
                f"COALESCE(SUM({d.json_int('e.payload', 'cache_write_tokens')}), 0) AS cw, "
                f"COALESCE(SUM({d.json_float('e.payload', 'cost_usd')}), 0) AS cost, "
                f"COALESCE(SUM(CASE WHEN {d.json_float('e.payload', 'cost_usd')} IS NULL THEN 0 ELSE 1 END), 0) "
                "AS reported "
                "FROM experiment_slots s JOIN runs r ON r.id = s.run_id "
                "JOIN reservations rv ON rv.run_id = r.id "
                "LEFT JOIN run_events e ON e.run_id = r.id AND e.type='usage.recorded' "
                "WHERE s.experiment_id=? GROUP BY s.arm, r.id, rv.reserved_tokens, rv.settled_tokens",
                (experiment_id,),
            ).fetchall()
        spend = Spend()
        for r in rows:
            tokens = {
                "input": int(r["i"]),
                "output": int(r["o"]),
                "cache_read": int(r["cr"]),
                "cache_write": int(r["cw"]),
            }
            totals = spend.tokens_by_arm.setdefault(r["arm"], dict.fromkeys(tokens, 0))
            for k, v in tokens.items():
                totals[k] += v
            if r["reported"]:
                spend.spent_usd += float(r["cost"])
                spend.reported_runs += 1
            elif price is not None:
                spend.spent_usd += price(r["arm"], tokens)
            if not r["settled"]:
                spend.reserved_by_arm[r["arm"]] = spend.reserved_by_arm.get(r["arm"], 0) + int(r["reserved"])
                spend.reserved_tokens_in_flight += int(r["reserved"])
        with self.connect() as conn:  # the model judge's cost is kept in the grade, apart from the agent's usage
            graded = conn.execute(
                "SELECT g.result AS result FROM run_grades g JOIN experiment_slots s ON s.run_id = g.run_id "
                "WHERE s.experiment_id=? AND g.grader='bench'",
                (experiment_id,),
            ).fetchall()
        for g in graded:
            judge = (d.load_json(g["result"]) or {}).get("judge")
            cost = judge.get("cost_usd") if isinstance(judge, dict) else None
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                spend.judge_usd += float(cost)
                spend.spent_usd += float(cost)
        return spend

    def record_scores(self, experiment_id: str, run_id: str, scores: dict[str, float], source: str) -> None:
        """Store metric values for a run of the experiment (upsert per metric). The run must fill one of the
        experiment's slots, else AdmissionError `run_not_in_experiment`."""
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM experiments WHERE id=?", (experiment_id,)).fetchone() is None:
                raise UnknownExperiment(experiment_id)
            linked = conn.execute("SELECT experiment_id FROM runs WHERE id=?", (run_id,)).fetchone()
            if linked is None or linked["experiment_id"] != experiment_id:
                raise AdmissionError(
                    "run_not_in_experiment", f"Run {run_id} is not part of experiment {experiment_id}."
                )
            stamp = now()
            for metric, value in scores.items():
                conn.execute(
                    "INSERT INTO experiment_scores (experiment_id, run_id, metric, value, source, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (experiment_id, run_id, metric) DO UPDATE SET "
                    "value=excluded.value, source=excluded.source, recorded_at=excluded.recorded_at",
                    (experiment_id, run_id, metric, float(value), source, stamp),
                )

    def experiment_scores(self, experiment_id: str) -> builtins.list[dict]:
        """Every stored score of the experiment: {run_id, metric, value, source}."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT run_id, metric, value, source FROM experiment_scores WHERE experiment_id=? "
                "ORDER BY run_id, metric",
                (experiment_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- grades and scores (phase 4.1) ---

    def record_grade(self, run_id: str, grader: str, result: dict) -> None:
        """Store a grader's raw result for a run; a second post by the same grader replaces the first.
        Raises UnknownRun."""
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is None:
                raise UnknownRun(run_id)
            conn.execute(
                f"INSERT INTO run_grades (run_id, grader, result, recorded_at) VALUES (?, ?, {self.d.jsonp}, ?) "
                "ON CONFLICT (run_id, grader) DO UPDATE SET result=excluded.result, recorded_at=excluded.recorded_at",
                (run_id, grader, self.d.dump_json(result), now()),
            )

    def run_grades(self, run_id: str) -> dict[str, dict]:
        """The run's grader results by grader name."""
        with self.connect() as conn:
            rows = conn.execute("SELECT grader, result FROM run_grades WHERE run_id=?", (run_id,)).fetchall()
        return {r["grader"]: self.d.load_json(r["result"]) for r in rows}

    def record_run_scores(self, run_id: str, rows: "builtins.list[ScoreRow]") -> int:
        """Upsert one row per (run, metric, version); scoring again replaces the value, error and note. Returns the
        number of rows written. Older versions' rows are never touched."""
        if not rows:
            return 0
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is None:
                raise UnknownRun(run_id)
            for r in rows:
                conn.execute(
                    "INSERT INTO run_scores (run_id, metric, version, value, error, note, scored_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (run_id, metric, version) DO UPDATE SET "
                    "value=excluded.value, error=excluded.error, note=excluded.note, scored_at=excluded.scored_at",
                    (run_id, r.metric, r.version, r.value, r.error, r.note, r.scored_at),
                )
        return len(rows)

    def run_scores(self, run_id: str, latest_only: bool = False) -> builtins.list[dict]:
        """{metric, version, value, error, note, scored_at} per stored row, ordered by metric then version.
        `latest_only` keeps the highest stored version of each metric."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT metric, version, value, error, note, scored_at FROM run_scores WHERE run_id=? "
                "ORDER BY metric, version",
                (run_id,),
            ).fetchall()
        out = [dict(r) for r in rows]
        if latest_only:
            out = list({r["metric"]: r for r in out}.values())  # ordered by version, so the last one wins
        return out

    def scores_for_runs(self, run_ids: "builtins.list[str]", metrics: "builtins.list[str]") -> dict[tuple, dict]:
        """(run_id, metric) -> {version, value, error, note} at the highest stored version of the metric, for the
        given runs and metric names. Runs or metrics with no stored row are absent."""
        if not run_ids or not metrics:
            return {}
        out: dict[tuple, dict] = {}
        with self.connect() as conn:
            for i in range(0, len(run_ids), 200):
                chunk = run_ids[i : i + 200]
                rows = conn.execute(
                    "SELECT run_id, metric, version, value, error, note FROM run_scores WHERE run_id IN "
                    f"({', '.join('?' * len(chunk))}) AND metric IN ({', '.join('?' * len(metrics))}) "
                    "ORDER BY version",
                    (*chunk, *metrics),
                ).fetchall()
                for r in rows:  # ascending version: the last row per key is the latest
                    out[(r["run_id"], r["metric"])] = {
                        "version": r["version"],
                        "value": r["value"],
                        "error": r["error"],
                        "note": r["note"],
                    }
        return out

    # --- stored reports (phase 4.4) ---

    def record_experiment_report(
        self,
        experiment_id: str,
        digest: str,
        format: str,
        metric_versions: dict[str, int | None],
        content_digest: str = "",
    ) -> None:
        """Remember that the report in artifact `digest` (format `json` or `md`) was built for the experiment.
        `content_digest` hashes the report without its `generated_at`, so a rebuild of unchanged data is found.
        Idempotent for the same (experiment, digest, format): the first row (and its time) stays."""
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM experiments WHERE id=?", (experiment_id,)).fetchone() is None:
                raise UnknownExperiment(experiment_id)
            conn.execute(
                f"INSERT INTO experiment_reports (experiment_id, digest, format, content_digest, metric_versions, "
                f"created_at) VALUES (?, ?, ?, ?, {self.d.jsonp}, ?) "
                "ON CONFLICT (experiment_id, digest, format) DO NOTHING",
                (experiment_id, digest, format, content_digest, self.d.dump_json(metric_versions), now()),
            )

    def experiment_reports(self, experiment_id: str) -> builtins.list[dict]:
        """{digest, format, metric_versions, created_at} of the stored reports, oldest first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT digest, format, metric_versions, created_at FROM experiment_reports "
                "WHERE experiment_id=? ORDER BY created_at, format, digest",
                (experiment_id,),
            ).fetchall()
        return [{**dict(r), "metric_versions": self.d.load_json(r["metric_versions"])} for r in rows]

    def latest_experiment_report(self, experiment_id: str, format: str) -> dict | None:
        """{digest, content_digest} of the newest stored report of this format, or None."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT digest, content_digest FROM experiment_reports WHERE experiment_id=? AND format=? "
                f"ORDER BY created_at DESC, {self.d.order_col} DESC LIMIT 1",
                (experiment_id, format),
            ).fetchone()
        return dict(row) if row else None

    def experiment_report_by_digest(self, digest: str) -> dict | None:
        """{experiment_id, format} of a stored report with this digest, or None."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT experiment_id, format FROM experiment_reports WHERE digest=? LIMIT 1", (digest,)
            ).fetchone()
        return dict(row) if row else None

    def run_data_inputs(self, run_id: str) -> tuple[RunRecord, builtins.list[dict]] | None:
        """The run record and its events as dicts ({seq, type, ts, payload}), or None for an unknown run."""
        detail = self.get(run_id)
        if detail is None:
            return None
        record = RunRecord.model_validate(detail.model_dump(exclude={"events"}))
        return record, [e.model_dump(exclude={"run_id"}) for e in detail.events]

    def run_ids_of_experiment(self, experiment_id: str) -> builtins.list[str]:
        """Every run linked to the experiment's slots (any attempt), oldest first."""
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM experiments WHERE id=?", (experiment_id,)).fetchone() is None:
                raise UnknownExperiment(experiment_id)
            rows = conn.execute(
                "SELECT r.id AS id FROM experiment_slots s JOIN runs r ON r.id = s.run_id "
                "WHERE s.experiment_id=? ORDER BY r.created_at, r.id",
                (experiment_id,),
            ).fetchall()
        return [r["id"] for r in rows]

    def experiment_run_facts(self, experiment_id: str) -> builtins.list[dict]:
        """One row per run linked to the experiment (any attempt): arm, attempt, slot_state, run_id, status,
        terminal_reason, created_at, finished_at, tokens (input, output, cache_read, cache_write), reported_cost
        (the provider's cost when any usage event carried one, else None) and turns (usage events)."""
        d = self.d
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM experiments WHERE id=?", (experiment_id,)).fetchone() is None:
                raise UnknownExperiment(experiment_id)
            rows = conn.execute(
                "SELECT s.arm AS arm, s.attempt AS attempt, s.state AS slot_state, r.id AS run_id, "
                "r.status AS status, r.terminal_reason AS terminal_reason, r.created_at AS created_at, "
                "r.finished_at AS finished_at, r.served_consistent AS served_consistent, "
                "r.served_values AS served_values, "
                f"COALESCE(SUM({d.json_int('e.payload', 'input_tokens')}), 0) AS i, "
                f"COALESCE(SUM({d.json_int('e.payload', 'output_tokens')}), 0) AS o, "
                f"COALESCE(SUM({d.json_int('e.payload', 'cache_read_tokens')}), 0) AS cr, "
                f"COALESCE(SUM({d.json_int('e.payload', 'cache_write_tokens')}), 0) AS cw, "
                f"COALESCE(SUM({d.json_float('e.payload', 'cost_usd')}), 0) AS cost, "
                f"COALESCE(SUM(CASE WHEN {d.json_float('e.payload', 'cost_usd')} IS NULL THEN 0 ELSE 1 END), 0) "
                "AS reported, COUNT(e.run_id) AS turns "
                "FROM experiment_slots s JOIN runs r ON r.id = s.run_id "
                "LEFT JOIN run_events e ON e.run_id = r.id AND e.type='usage.recorded' "
                "WHERE s.experiment_id=? GROUP BY s.arm, s.attempt, s.state, r.id, r.status, r.terminal_reason, "
                "r.created_at, r.finished_at, r.served_consistent, r.served_values ORDER BY r.created_at, r.id",
                (experiment_id,),
            ).fetchall()
        return [
            {
                "arm": r["arm"],
                "attempt": r["attempt"],
                "slot_state": r["slot_state"],
                "run_id": r["run_id"],
                "status": r["status"],
                "terminal_reason": r["terminal_reason"],
                "created_at": r["created_at"],
                "finished_at": r["finished_at"],
                "served_consistent": None if r["served_consistent"] is None else bool(r["served_consistent"]),
                "served_values": json.loads(r["served_values"]) if r["served_values"] else None,
                "tokens": {
                    "input": int(r["i"]),
                    "output": int(r["o"]),
                    "cache_read": int(r["cr"]),
                    "cache_write": int(r["cw"]),
                },
                "reported_cost": float(r["cost"]) if r["reported"] else None,
                "turns": int(r["turns"]),
            }
            for r in rows
        ]

    def token_history(self, definition_digest: str, profile_digest: str, limit: int = 50) -> builtins.list[dict]:
        """Token use of the newest `limit` finished agent runs with this definition and profile, as
        {"input_tokens", "output_tokens"} per run. Runs lost to infrastructure and cancelled runs are left
        out: their usage is partial. Only runs that reported usage count."""
        d = self.d
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT r.id AS id, r.terminal_reason AS reason, "
                f"COALESCE(SUM({d.json_int('e.payload', 'input_tokens')}), 0) AS i, "
                f"COALESCE(SUM({d.json_int('e.payload', 'output_tokens')}), 0) AS o, COUNT(e.run_id) AS n "
                "FROM runs r LEFT JOIN run_events e ON e.run_id = r.id AND e.type='usage.recorded' "
                "WHERE r.definition_digest=? AND r.profile_digest=? AND r.status IN ('succeeded', 'failed') "
                "AND r.kind='agent' GROUP BY r.id, r.terminal_reason, r.finished_at "
                f"ORDER BY r.finished_at DESC, r.id DESC LIMIT ?",
                (definition_digest, profile_digest, limit * 2),
            ).fetchall()
        kept = [r for r in rows if r["n"] and not is_loss(ending_of(r["reason"]))]
        return [{"input_tokens": int(r["i"]), "output_tokens": int(r["o"])} for r in kept[:limit]]

    def admit_decision(
        self, decision: DecisionTask, *, reserve: int, max_duration_seconds: int, account_id: str = "default"
    ) -> str:
        """Reserve `reserve` tokens and queue a decision run (kind "decision") in one transaction."""
        budget = Budget(max_tokens=reserve, max_duration_seconds=max_duration_seconds, max_turns=1)
        run_id = uuid.uuid4().hex
        task = TaskPayload(kind="decision", budget=budget, reserved_tokens=reserve, decision=decision).model_dump_json()
        profile_id = decision.profile.id
        with self._transaction() as conn:
            account = conn.execute(
                "SELECT * FROM budget_accounts WHERE id=?" + self.d.row_lock,
                (account_id,),
            ).fetchone()
            if account is None:
                raise AdmissionError("no_account", f"Unknown budget account: {account_id}")
            free = account["limit_tokens"] - account["reserved_tokens"] - account["spent_tokens"]
            if reserve > free:
                raise AdmissionError("insufficient_budget", f"Needs {reserve} tokens, {free} available.")
            conn.execute(
                "UPDATE budget_accounts SET reserved_tokens = reserved_tokens + ? WHERE id=?", (reserve, account_id)
            )
            conn.execute(
                "INSERT INTO runs (id, status, account_id, agent_id, git_rev, dirty, "
                "definition_digest, profile_digest, "
                f"effective_budget, reserved_tokens, created_at, task, kind, model_profile) "
                f"VALUES (?, 'admitted', ?, ?, NULL, 0, ?, ?, {self.d.jsonp}, ?, ?, ?, 'decision', ?)",
                (
                    run_id,
                    account_id,
                    f"decision:{profile_id}",
                    decision.profile_digest,
                    decision.profile_digest,
                    budget.model_dump_json(),
                    reserve,
                    now(),
                    task,
                    profile_id,
                ),
            )
            conn.execute(
                "INSERT INTO reservations (run_id, account_id, reserved_tokens) VALUES (?, ?, ?)",
                (run_id, account_id, reserve),
            )
            _append(self.d, conn, run_id, "task.created", {"kind": "decision", "profile_id": profile_id})
            _append(
                self.d,
                conn,
                run_id,
                "task.admitted",
                {"reserved_tokens": reserve, "request_bytes": decision.request.request_bytes()},
            )
        return run_id

    def append(self, run_id: str, type: str, payload: dict | None = None, *, status: str | None = None) -> None:
        """Append an event, optionally moving the run to `status` in the same transaction."""
        with self._transaction() as conn:
            if status:
                conn.execute("UPDATE runs SET status=? WHERE id=?", (status, run_id))
            _append(self.d, conn, run_id, type, payload)

    def settle(self, run_id: str, *, tokens_used: int, status: str, terminal_reason: str) -> None:
        """Charge the actual usage, return the unused reservation and close the run."""
        with self._transaction() as conn:
            _settle(self.d, conn, run_id, tokens_used, status, terminal_reason)
        self._notify_terminal(run_id)

    def release(self, run_id: str, reason: str) -> None:
        """Cancel a run that never used anything."""
        self.settle(run_id, tokens_used=0, status="cancelled", terminal_reason=reason)

    # --- artifacts (bytes live in an ArtifactStore; the ledger holds refs) ---

    def check_artifact_room(
        self,
        run_id: str,
        token: int | None,
        size: int,
        *,
        digest: str | None = None,
        name: str | None = None,
        worker_id: str | None = None,
    ) -> None:
        """Fencing and per-run limits, before any bytes are stored. An upload already recorded
        under the same (digest, name) only needs the fencing check."""
        with self.connect() as conn:
            if (
                digest is not None
                and conn.execute(
                    "SELECT 1 FROM run_artifacts WHERE run_id=? AND digest=? AND name=?", (run_id, digest, name)
                ).fetchone()
            ):
                if token is not None:
                    _check_lease(self.d, conn, run_id, token, worker_id)
                return
            _artifact_guard(self.d, conn, run_id, token, size, worker_id)

    def add_artifact(self, run_id: str, token: int | None, ref: ArtifactRef, *, worker_id: str | None = None) -> None:
        """Record a ref and emit `artifact.stored`. Idempotent for the same (digest, name), so a
        retried upload does not double count. `token=None` skips fencing (in-process use)."""
        with self._transaction() as conn:
            _lock_run(self.d, conn, run_id)
            if conn.execute(
                "SELECT 1 FROM run_artifacts WHERE run_id=? AND digest=? AND name=?", (run_id, ref.digest, ref.name)
            ).fetchone():
                if token is not None:
                    _check_lease(self.d, conn, run_id, token, worker_id)
                return
            _artifact_guard(self.d, conn, run_id, token, ref.size, worker_id)
            _lock_run(self.d, conn, run_id)
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM run_artifacts WHERE run_id=?", (run_id,)
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO run_artifacts (run_id, seq, digest, size, mime, name) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, seq, ref.digest, ref.size, ref.mime, ref.name),
            )
            _append(self.d, conn, run_id, "artifact.stored", ref.model_dump(include={"name", "digest", "size", "mime"}))

    def artifacts(self, run_id: str) -> builtins.list[ArtifactRef]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT digest, size, mime, name FROM run_artifacts WHERE run_id=? ORDER BY seq", (run_id,)
            ).fetchall()
        return [ArtifactRef(**dict(r)) for r in rows]

    def artifact_by_digest(self, digest: str) -> ArtifactRef | None:
        """The earliest recorded ref for this digest, or None: only recorded digests may be served."""
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT digest, size, mime, name FROM run_artifacts WHERE digest=? "
                f"ORDER BY {self.d.order_col} LIMIT 1",
                (digest,),
            ).fetchone()
        return ArtifactRef(**dict(row)) if row else None

    # --- principals and audit (only token hashes are stored; see auth.py) ---

    def register_api_token(
        self, name: str, scopes: "tuple[str, ...]", token_hash: str, expires_at: str | None = None
    ) -> str:
        """Store the hash of a new API token and return its id. Idempotent for an existing hash.
        `expires_at` (ISO, UTC) is optional; without it the token never expires."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO api_tokens (id, name, token_hash, scopes, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(token_hash) DO NOTHING",
                (uuid.uuid4().hex[:12], name, token_hash, ",".join(scopes), now(), expires_at),
            )
            return conn.execute("SELECT id FROM api_tokens WHERE token_hash=?", (token_hash,)).fetchone()["id"]

    def api_token_by_hash(self, token_hash: str) -> dict | None:
        """The live (not revoked) token with this hash as {id, name, scopes, token_hash, expires_at}, or None.
        Expiry is judged by the caller (auth.verify_api_token)."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, name, scopes, token_hash, expires_at FROM api_tokens "
                "WHERE token_hash=? AND revoked_at IS NULL",
                (token_hash,),
            ).fetchone()
        return None if row is None else {**dict(row), "scopes": tuple(s for s in row["scopes"].split(",") if s)}

    def list_api_tokens(self) -> builtins.list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT id, name, scopes, created_at, revoked_at, expires_at FROM api_tokens "
                f"ORDER BY created_at, {self.d.order_col}"
            ).fetchall()
        return [{**dict(r), "scopes": [s for s in r["scopes"].split(",") if s]} for r in rows]

    def revoke_api_token(self, token_id: str) -> bool:
        """True when a live token was revoked."""
        with self._transaction() as conn:
            return (
                conn.execute(
                    "UPDATE api_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (now(), token_id)
                ).rowcount
                > 0
            )

    def register_worker_credential(self, worker_id: str, token_hash: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO worker_credentials (worker_id, token_hash, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT DO NOTHING",
                (worker_id, token_hash, now()),
            )

    def worker_by_hash(self, token_hash: str) -> dict | None:
        """The live credential with this hash as {worker_id, token_hash}, or None."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT worker_id, token_hash FROM worker_credentials WHERE token_hash=? AND revoked_at IS NULL",
                (token_hash,),
            ).fetchone()
        return None if row is None else dict(row)

    def list_worker_credentials(self) -> builtins.list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT worker_id, created_at, revoked_at FROM worker_credentials "
                f"ORDER BY created_at, {self.d.order_col}"
            ).fetchall()
        return [dict(r) for r in rows]

    def revoke_worker(self, worker_id: str) -> int:
        """Revoke every live credential of `worker_id`; returns how many."""
        with self._transaction() as conn:
            return conn.execute(
                "UPDATE worker_credentials SET revoked_at=? WHERE worker_id=? AND revoked_at IS NULL",
                (now(), worker_id),
            ).rowcount

    def audit(self, principal: str, action: str, target: str, outcome: str, client: str) -> None:
        """Append one audit row. Callers pass identifiers only: never bodies, tokens or secrets."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO audit_log (ts, principal, action, target, outcome, client) VALUES (?, ?, ?, ?, ?, ?)",
                (now(), principal, action[:200], target[:500], outcome[:200], client[:100]),
            )

    def audit_after(self, after: int = 0, limit: int = 100) -> builtins.list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log WHERE seq>? ORDER BY seq LIMIT ?", (after, limit)).fetchall()
        return [dict(r) for r in rows]

    # --- registry aliases (A.6) ---

    def record_alias_move(
        self,
        *,
        agent: str,
        alias: str,
        repository: str,
        from_digest: str,
        to_digest: str,
        experiment_id: str,
        report_digest: str,
        verdict: str,
        forced: bool,
        reason: str,
        actor: str,
    ) -> None:
        """Append one alias move. The registry holds the same record as a referrer of the new target."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO alias_moves (ts, agent, alias, repository, from_digest, to_digest, experiment_id, "
                "report_digest, verdict, forced, reason, actor) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now(),
                    agent,
                    alias,
                    repository,
                    from_digest,
                    to_digest,
                    experiment_id,
                    report_digest,
                    verdict,
                    int(forced),
                    reason,
                    actor,
                ),
            )

    def alias_moves(self, agent: str, alias: str) -> builtins.list[dict]:
        """Every move of `agent@alias`, oldest first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM alias_moves WHERE agent=? AND alias=? ORDER BY seq", (agent, alias)
            ).fetchall()
        return [{**dict(r), "forced": bool(r["forced"])} for r in rows]

    # --- artifact state (A.3): what this project has published ---

    def set_artifact_state(
        self,
        *,
        address: str,
        kind: str,
        name: str,
        version: str,
        digest: str,
        manifest_digest: str,
        reference: str,
    ) -> None:
        """Record (or update) one published artifact. The registry holds the content; this is the local record of
        what was published, by address (`component/skill/tdd`, `agent/research-analyst`)."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO artifact_state (address, kind, name, version, digest, manifest_digest, reference, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (address) DO UPDATE SET "
                "kind=excluded.kind, name=excluded.name, version=excluded.version, digest=excluded.digest, "
                "manifest_digest=excluded.manifest_digest, reference=excluded.reference, "
                "updated_at=excluded.updated_at",
                (address, kind, name, version, digest, manifest_digest, reference, now()),
            )

    def artifact_state(self, address: str | None = None) -> builtins.list[dict]:
        """The recorded artifacts, one address or all, by address."""
        with self.connect() as conn:
            if address is None:
                rows = conn.execute("SELECT * FROM artifact_state ORDER BY address").fetchall()
            else:
                rows = conn.execute("SELECT * FROM artifact_state WHERE address=?", (address,)).fetchall()
        return [dict(r) for r in rows]

    def forget_artifact_state(self, address: str) -> None:
        """Drop the record of an artifact that is no longer declared (the registry keeps its content)."""
        with self._transaction() as conn:
            conn.execute("DELETE FROM artifact_state WHERE address=?", (address,))

    def alias_moves_of_digest(self, digest: str) -> builtins.list[dict]:
        """The latest move of each alias that ended on `digest`."""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM alias_moves WHERE to_digest=? ORDER BY seq DESC", (digest,)).fetchall()
        latest: dict[tuple[str, str], dict] = {}
        for row in rows:
            latest.setdefault((row["agent"], row["alias"]), {**dict(row), "forced": bool(row["forced"])})
        return sorted(latest.values(), key=lambda r: (r["agent"], r["alias"]))

    def experiments_using(
        self, *, agent: str | None = None, digest: str | None = None, limit: int = 200
    ) -> builtins.list[str]:
        """Experiment ids that used an agent (the experiment index) or mention a digest in their stored spec or
        arms. The digest scan is over the newest `limit` experiments, in Python, so it works on every backend."""
        found: set[str] = set()
        with self.connect() as conn:
            if agent is not None:
                rows = conn.execute(
                    "SELECT experiment_id FROM experiment_index WHERE kind='agent' AND value=?",
                    (agent,),
                ).fetchall()
                found |= {r["experiment_id"] for r in rows}
            if digest is not None:
                rows = conn.execute(
                    f"SELECT id, spec_yaml, arms FROM experiments ORDER BY created_at DESC LIMIT {int(limit)}"
                ).fetchall()
                found |= {r["id"] for r in rows if digest in str(r["spec_yaml"]) or digest in str(r["arms"])}
        return sorted(found)

    def runs_using(self, *, agent: str | None = None, digest: str | None = None, limit: int = 10) -> builtins.list[str]:
        """Recent runs of an agent, or recent runs whose stored task mentions a digest (the pinned components
        are inside the task JSON; the scan is in Python so it works on every backend)."""
        with self.connect() as conn:
            if agent is not None:
                rows = conn.execute(
                    "SELECT id, status FROM runs WHERE agent_id=? ORDER BY created_at DESC LIMIT ?",
                    (agent, limit),
                ).fetchall()
                return [f"{r['id']} ({r['status']})" for r in rows]
            rows = conn.execute("SELECT id, status, task FROM runs ORDER BY created_at DESC LIMIT 1000").fetchall()
        hits = [f"{r['id']} ({r['status']})" for r in rows if r["task"] and digest and digest in str(r["task"])]
        return hits[:limit]

    # --- observability (step 14) ---

    def unexported_runs(self, limit: int = 20) -> builtins.list[str]:
        """Terminal runs not yet exported over OTLP, oldest first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id FROM runs WHERE status IN ('succeeded', 'failed', 'cancelled') "
                f"AND id NOT IN (SELECT run_id FROM otel_exports) ORDER BY finished_at, {self.d.order_col} LIMIT ?",
                (limit,),
            ).fetchall()
        return [r["id"] for r in rows]

    def mark_exported(self, run_id: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO otel_exports (run_id, exported_at) VALUES (?, ?) ON CONFLICT DO NOTHING", (run_id, now())
            )

    def metrics(self) -> dict:
        """Aggregates for GET /api/v1/metrics, computed in SQL (events are never loaded into Python)."""
        d = self.d
        with self.connect() as conn:

            def one(sql):
                return conn.execute(sql).fetchone()

            usage = one(
                f"SELECT COALESCE(SUM({d.json_int('payload', 'input_tokens')}), 0) AS i, "
                f"COALESCE(SUM({d.json_int('payload', 'output_tokens')}), 0) AS o, "
                f"COALESCE(SUM({d.json_int('payload', 'cache_read_tokens')}), 0) AS cr, "
                f"COALESCE(SUM({d.json_int('payload', 'cache_write_tokens')}), 0) AS cw, "
                f"COALESCE(SUM({d.json_int('payload', 'reasoning_tokens')}), 0) AS rt, "
                f"COALESCE(SUM({d.json_float('payload', 'cost_usd')}), 0) AS cost "
                "FROM run_events WHERE type='usage.recorded'"
            )
            duration = one(
                f"SELECT COUNT(*) AS n, COALESCE(SUM({d.seconds_between('created_at', 'finished_at')}), 0) AS s "
                "FROM runs WHERE finished_at IS NOT NULL"
            )
            return {
                "runs": {
                    (r["status"], r["kind"]): r["n"]
                    for r in conn.execute("SELECT status, kind, COUNT(*) AS n FROM runs GROUP BY status, kind")
                },
                "tokens": {"input": int(usage["i"]), "output": int(usage["o"])},
                "reasoning_tokens": int(usage["rt"]),
                "cost_usd": float(usage["cost"]),
                "cached_tokens": {"read": int(usage["cr"]), "write": int(usage["cw"])},
                "tokens_reserved_open": int(
                    one("SELECT COALESCE(SUM(reserved_tokens), 0) AS n FROM reservations WHERE settled_tokens IS NULL")[
                        "n"
                    ]
                ),
                "duration_count": duration["n"],
                "duration_sum": max(float(duration["s"]), 0.0),
                "exhaustions": {
                    r["terminal_reason"].removesuffix("_exhausted"): r["n"]
                    for r in conn.execute(
                        "SELECT terminal_reason, COUNT(*) AS n FROM runs WHERE terminal_reason IN "
                        "('tokens_exhausted', 'turns_exhausted', 'duration_exhausted') GROUP BY terminal_reason"
                    )
                },
                "worker_lost": one("SELECT COUNT(*) AS n FROM runs WHERE terminal_reason='worker_lost'")["n"],
                "tool_calls": {
                    bool(r["e"]): r["n"]
                    for r in conn.execute(
                        f"SELECT {d.json_bool('payload', 'is_error')} AS e, COUNT(*) AS n "
                        "FROM run_events WHERE type='tool.result' GROUP BY e"
                    )
                },
                "artifact_bytes": int(one("SELECT COALESCE(SUM(size), 0) AS n FROM run_artifacts")["n"]),
            }

    # --- queue and leases (worker side; see packages/contracts/CONTRACTS.md) ---

    def claim(self, worker_id: str, lease_seconds: float, now: float) -> Lease | None:
        """Lease the oldest queued run to `worker_id`, or None when the queue is empty."""
        with self._transaction() as conn:
            # Postgres: FOR UPDATE SKIP LOCKED makes this a durable queue safe for many claimers.
            row = conn.execute(
                "SELECT id, task FROM runs WHERE status='admitted' AND task IS NOT NULL "
                f"ORDER BY created_at, {self.d.order_col} LIMIT 1" + self.d.skip_locked
            ).fetchone()
            if row is None:
                return None
            previous = conn.execute("SELECT fencing_token FROM leases WHERE run_id=?", (row["id"],)).fetchone()
            token = (previous["fencing_token"] if previous else 0) + 1
            expires = now + lease_seconds
            conn.execute(
                "INSERT INTO leases (run_id, worker_id, fencing_token, expires_at, last_wseq) VALUES (?, ?, ?, ?, 0) "
                "ON CONFLICT(run_id) DO UPDATE SET worker_id=excluded.worker_id, fencing_token=excluded.fencing_token, "
                "expires_at=excluded.expires_at, last_wseq=0",
                (row["id"], worker_id, token, expires),
            )
            conn.execute("UPDATE runs SET status='leased' WHERE id=?", (row["id"],))
            _append(self.d, conn, row["id"], "lease.granted", {"worker_id": worker_id, "fencing_token": token})
        return Lease(
            run_id=row["id"], fencing_token=token, expires_at=expires, task=TaskPayload.model_validate_json(row["task"])
        )

    def heartbeat(
        self, run_id: str, token: int, lease_seconds: float, now: float, *, worker_id: str | None = None
    ) -> bool:
        """Extend the lease and return whether cancellation was requested. An already-expired lease
        cannot be revived: the sweep settles it."""
        with self._transaction() as conn:
            lease = _check_lease(self.d, conn, run_id, token, worker_id)
            if lease["expires_at"] < now:
                raise FencingError("lease expired")
            conn.execute("UPDATE leases SET expires_at=? WHERE run_id=?", (now + lease_seconds, run_id))
            return bool(lease["cancel_requested"])

    def report(
        self,
        run_id: str,
        token: int,
        wseq: int,
        type: str,
        payload: dict | None = None,
        status: str | None = None,
        *,
        worker_id: str | None = None,
    ) -> bool:
        """Append a worker event exactly once (a duplicate wseq is ignored) and return whether
        cancellation was requested."""
        if type.startswith(RESERVED_PREFIXES):
            raise ValueError(f"Event type is reserved: {type}")
        if status is not None and status not in WORKER_STATUSES:
            raise ValueError(f"Workers may not set status {status}")
        with self._transaction() as conn:
            lease = _check_lease(self.d, conn, run_id, token, worker_id)
            last = lease["last_wseq"]
            if wseq <= last:
                return bool(lease["cancel_requested"])
            if wseq != last + 1:
                raise SequenceGap(f"expected wseq {last + 1}, got {wseq}")
            if status:
                conn.execute("UPDATE runs SET status=? WHERE id=?", (status, run_id))
            _append(self.d, conn, run_id, type, payload)
            conn.execute("UPDATE leases SET last_wseq=? WHERE run_id=?", (wseq, run_id))
            return bool(lease["cancel_requested"])

    def finish(
        self,
        run_id: str,
        token: int,
        *,
        tokens_used: int,
        status: str,
        terminal_reason: str,
        worker_id: str | None = None,
    ) -> None:
        """Settle the run on behalf of the lease holder. A second finish is a FencingError.

        Charges max(reported tokens, recorded usage), capped at the reservation (see `_settle`)."""
        with self._transaction() as conn:
            _check_lease(self.d, conn, run_id, token, worker_id)
            _settle(self.d, conn, run_id, tokens_used, status, terminal_reason)
        self._notify_terminal(run_id)

    def expire_leases(self, now: float) -> int:
        """Fail runs whose lease lapsed (or that hold none from before leases existed). Their spend
        is the usage the worker recorded, or the whole reservation when it recorded none (fail closed).
        Queued runs are untouched.
        Legacy queued runs without a stored task could never run and are failed too."""
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT r.id, r.reserved_tokens, l.worker_id, l.fencing_token FROM runs r "
                "LEFT JOIN leases l ON l.run_id = r.id "
                "WHERE (r.status IN ('leased', 'running') AND (l.run_id IS NULL OR l.expires_at < ?)) "
                "OR (r.status = 'admitted' AND r.task IS NULL)" + (" FOR UPDATE OF r" if self.d.row_lock else ""),
                (now,),
            ).fetchall()
            for r in rows:
                if r["worker_id"] is not None:
                    _append(
                        self.d,
                        conn,
                        r["id"],
                        "lease.expired",
                        {"worker_id": r["worker_id"], "fencing_token": r["fencing_token"]},
                    )
                _settle(self.d, conn, r["id"], 0, "failed", "worker_lost", fail_closed=True)
        for r in rows:
            self._notify_terminal(r["id"])
        return len(rows)


def _check_lease(d, conn, run_id: str, token: int, worker_id: str | None = None):
    """`worker_id` (the authenticated worker) must be the lease holder; None skips the check (in-process use)."""
    row = conn.execute(
        "SELECT l.*, r.status, r.cancel_requested FROM leases l JOIN runs r ON r.id = l.run_id WHERE l.run_id=?"
        + (" FOR UPDATE OF l, r" if d.row_lock else ""),
        (run_id,),
    ).fetchone()
    if row is None or row["fencing_token"] != token or row["status"] in TERMINAL:
        raise FencingError(f"Stale or unknown lease for run {run_id}")
    if worker_id is not None and row["worker_id"] != worker_id:
        raise FencingError(f"Lease for run {run_id} is held by another worker")
    return row


def _artifact_guard(d, conn, run_id: str, token: int | None, size: int, worker_id: str | None = None) -> None:
    if token is not None:
        _check_lease(d, conn, run_id, token, worker_id)
    elif conn.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is None:
        raise ArtifactRejected("unknown_run")
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS total FROM run_artifacts WHERE run_id=?", (run_id,)
    ).fetchone()
    if row["n"] + 1 > MAX_RUN_ARTIFACTS or int(row["total"]) + size > MAX_RUN_ARTIFACT_BYTES:
        raise ArtifactRejected("run_limit")


def _recorded_usage(d, conn, run_id: str) -> int:
    """Sum of the per-turn usage the worker reported through usage.recorded events."""
    return sum(
        d.load_json(row["payload"]).get("total_tokens", 0)
        for row in conn.execute("SELECT payload FROM run_events WHERE run_id=? AND type='usage.recorded'", (run_id,))
    )


def _settle(
    d, conn, run_id: str, tokens_used: int, status: str, terminal_reason: str, *, fail_closed: bool = False
) -> None:
    """Charge min(max(reported, recorded), reservation) and close the run, on every settle path.

    Policy for over-reporting: clamp, do not reject. A figure above the reservation cannot be real spend the
    ledger admitted, so it is capped at the reservation, a `budget.overreport` event records the reported and
    charged values, and the run keeps its outcome (rejecting would strand the run and its reservation).
    `fail_closed` (lease expiry) charges the whole reservation when the worker recorded nothing."""
    if status not in TERMINAL:
        raise ValueError(f"Invalid terminal status: {status}")
    if tokens_used < 0:
        raise ValueError("tokens_used must not be negative")
    res = conn.execute("SELECT * FROM reservations WHERE run_id=?" + d.row_lock, (run_id,)).fetchone()
    if res is None or res["settled_tokens"] is not None:
        raise AdmissionError("not_open", f"Run {run_id} has no open reservation.")
    reserved = res["reserved_tokens"]
    recorded = _recorded_usage(d, conn, run_id)
    claimed = max(tokens_used, recorded)
    if fail_closed and claimed == 0:
        claimed = reserved
    charged = min(claimed, reserved)
    if claimed > reserved:
        _append(
            d,
            conn,
            run_id,
            "budget.overreport",
            {
                "reported_tokens": tokens_used,
                "recorded_tokens": recorded,
                "reserved_tokens": reserved,
                "charged_tokens": charged,
            },
        )
    released = reserved - charged
    conn.execute(
        "UPDATE reservations SET settled_tokens=?, released_tokens=? WHERE run_id=?", (charged, released, run_id)
    )
    conn.execute(
        "UPDATE budget_accounts SET reserved_tokens = reserved_tokens - ?, spent_tokens = spent_tokens + ? WHERE id=?",
        (reserved, charged, res["account_id"]),
    )
    consistent, values = served_summary(
        [
            served
            for row in conn.execute(
                "SELECT payload FROM run_events WHERE run_id=? AND type='model.response' ORDER BY seq", (run_id,)
            )
            if isinstance(served := d.load_json(row["payload"]).get("served"), dict)
        ]
    )
    conn.execute(
        "UPDATE runs SET status=?, tokens_used=?, terminal_reason=?, finished_at=?, served_consistent=?, "
        "served_values=? WHERE id=?",
        (
            status,
            charged,
            terminal_reason,
            now(),
            consistent,
            None if values is None else json.dumps(values, sort_keys=True),
            run_id,
        ),
    )
    _append(
        d,
        conn,
        run_id,
        f"task.{status}",
        {"tokens_used": charged, "released_tokens": released, "terminal_reason": terminal_reason},
    )
