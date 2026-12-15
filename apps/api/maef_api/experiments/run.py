"""The experiment scheduler: submits an experiment's planned slots as runs, a few at a time, and finishes it.

The ledger is the only state. A `Scheduler` rebuilds its work list from the stored slots every time it starts,
so a crash, a stop or a new process resumes by running a new `Scheduler` on the same experiment.

How a slot ends decides what happens next:
- an agent ending (succeeded, failed, cancelled) is the result; the slot is done;
- an infrastructure ending says nothing about the agent: the slot gets a new attempt (up to `max_attempts`,
  put back at the front of the queue) and is abandoned once the attempts are used up;
- a configuration ending (see endings.py) repeats identically on every retry: the slot is abandoned at once,
  never retried. When `CONFIG_STOP_AFTER` slots have ended with the same reason the scheduler stops with that
  reason as `stop_reason` and submits nothing more (runs in flight finish on their own, as in any stop). A resume
  counts afresh, so after fixing the cause it starts again: slots abandoned for a configuration ending are planned
  again with a fresh attempt (slots abandoned after exhausting infrastructure attempts stay abandoned).

Cost guard (phase 3.4): with a dollar `ceiling_usd` the scheduler refuses to start when an arm's price is
unknown (`price_unknown`), and before each submit adds up what is spent, what unsettled runs may still cost
(their reservations at the arm's dearer price) and this run's own worst case. Over the ceiling it submits
nothing more and stops with reason `ceiling`; a resume with the same ceiling stops again at once, a higher
ceiling (`set_ceiling`) lets it go on. Runs already submitted finish on their own, as in any stop. Free arms
count as 0. No ceiling, no guard.

Remote stop: on every poll the scheduler reads the stored experiment status; if another client set it to
`stopped` it submits nothing more and returns a `stopped` result with the stored reason.

The scheduler talks to the platform through `ExperimentBackend`, so the same loop runs in-process
(`LocalBackend`) or from a client over HTTP (`HttpBackend`).
"""

import random
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

import yaml

from ..bench.suites import require_family
from ..definitions import ResolveError
from ..endings import is_loss
from ..ledger import Ledger, Spend
from ..models import (
    BudgetOverride,
    ExperimentRecord,
    ExperimentSlot,
    ModelEndpointProfile,
    RunRecord,
    RunRequest,
    SlotKey,
    Variant,
)
from ..runs import AdmissionRejected, Runs
from .cost import price_kind, pricer, reservation_usd
from .spec import ExperimentSpec

# No arm runs more than this many times in a row in `order_slots` (when every block has every arm).
MAX_RUN_OF_SAME_ARM = 2

# Slots that must end with the same configuration reason before the experiment stops.
CONFIG_STOP_AFTER = 2

LIVE_STATUSES = ("admitted", "leased", "running")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")


class SchedulerError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class SubmitRefused(Exception):
    """The platform refused to admit a run for a slot (`code` is the admission code, e.g. `slot_taken`)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ExperimentBackend(Protocol):
    def experiment(self, experiment_id: str) -> ExperimentRecord: ...

    def slots(self, experiment_id: str) -> list[ExperimentSlot]: ...

    def spec(self, experiment_id: str) -> ExperimentSpec: ...

    def set_status(self, experiment_id: str, status: str, reason: str | None = None) -> None: ...

    def add_attempt(self, key: SlotKey) -> int: ...

    def abandon(self, key: SlotKey) -> None: ...

    def submit(
        self,
        agent_ref: str,
        instruction: str,
        budget: BudgetOverride | None,
        slot: SlotKey,
        overrides: Variant | None = None,
        revision: str | None = None,
    ) -> str:
        """Admit a run for the slot and return its id (`overrides`: the arm's inline overlay, if it has one;
        `revision`: the committed definition the arm is pinned to, if it has one).
        Raises SubmitRefused when admission says no."""
        ...

    def run(self, run_id: str) -> RunRecord | None: ...

    def arm_profiles(self, experiment_id: str) -> dict[str, ModelEndpointProfile]:
        """The model profile each arm's runs are pinned to (re-read on every call)."""
        ...

    def reservation(
        self,
        agent_ref: str,
        instruction: str,
        budget: BudgetOverride | None,
        overrides: Variant | None = None,
        revision: str | None = None,
    ) -> int:
        """The tokens admission would reserve for this run."""
        ...

    def spend(self, experiment_id: str) -> Spend:
        """What the experiment's runs cost so far, priced with the arm profiles, and what is in flight."""
        ...

    def set_ceiling(self, experiment_id: str, usd: float | None) -> None: ...


class LocalBackend:
    """The scheduler's backend in the API process: the ledger and `Runs` directly."""

    def __init__(self, ledger: Ledger, runs: Runs):
        self.ledger, self.runs = ledger, runs
        self._profiles: dict[str, dict[str, ModelEndpointProfile]] = {}

    def experiment(self, experiment_id: str) -> ExperimentRecord:
        record = self.ledger.get_experiment(experiment_id)
        if record is None:
            raise SchedulerError("experiment_unknown", f"Unknown experiment: {experiment_id}")
        return record

    def slots(self, experiment_id: str) -> list[ExperimentSlot]:
        return self.ledger.experiment_slots(experiment_id)

    def spec(self, experiment_id: str) -> ExperimentSpec:
        data = self.ledger.experiment_spec(experiment_id)
        if data is None:
            raise SchedulerError("experiment_unknown", f"Unknown experiment: {experiment_id}")
        spec = ExperimentSpec.model_validate(yaml.safe_load(data))
        spec._root = getattr(self.runs.definitions, "repo_root", None)  # task suites live in the API's project
        return spec

    def set_status(self, experiment_id: str, status: str, reason: str | None = None) -> None:
        self.ledger.set_experiment_status(experiment_id, status, reason)

    def add_attempt(self, key: SlotKey) -> int:
        return self.ledger.add_attempt(key)

    def abandon(self, key: SlotKey) -> None:
        self.ledger.abandon_slot(key)

    def submit(
        self,
        agent_ref: str,
        instruction: str,
        budget: BudgetOverride | None,
        slot: SlotKey,
        overrides: Variant | None = None,
        revision: str | None = None,
    ) -> str:
        try:
            record = self.runs.submit(
                RunRequest(
                    agent_id=agent_ref,
                    instruction=instruction,
                    budget=budget,
                    experiment=slot,
                    overrides=overrides,
                    agent_revision=revision,
                )
            )
        except AdmissionRejected as exc:
            raise SubmitRefused(exc.code, exc.message) from exc
        return record.id

    def run(self, run_id: str) -> RunRecord | None:
        detail = self.ledger.get(run_id)
        return RunRecord.model_validate(detail.model_dump(exclude={"events"})) if detail else None

    def arm_profiles(self, experiment_id: str) -> dict[str, ModelEndpointProfile]:
        """Pinned the way `submit` pins them: through the project's definitions."""
        spec = self.spec(experiment_id)
        try:
            profiles = {
                name: self.runs.definitions.resolve(arm.agent, revision=arm.revision, overrides=arm.overrides).profile
                for name, arm in spec.arms.items()
            }
        except ResolveError as exc:
            raise SchedulerError("definition_unresolved", str(exc)) from exc
        self._profiles[experiment_id] = profiles
        return profiles

    def reservation(
        self,
        agent_ref: str,
        instruction: str,
        budget: BudgetOverride | None,
        overrides: Variant | None = None,
        revision: str | None = None,
    ) -> int:
        try:
            return self.runs.reservation(agent_ref, instruction, budget, overrides, revision)
        except ResolveError as exc:
            raise SchedulerError("definition_unresolved", str(exc)) from exc

    def spend(self, experiment_id: str) -> Spend:
        profiles = self._profiles.get(experiment_id) or self.arm_profiles(experiment_id)
        return self.ledger.experiment_spend(experiment_id, pricer(profiles))

    def set_ceiling(self, experiment_id: str, usd: float | None) -> None:
        self.ledger.set_ceiling(experiment_id, usd)


class _Slotlike(Protocol):
    arm: str
    seed: int
    noise: int
    repeat: int


S = TypeVar("S", bound=_Slotlike)


def _arm_extras(arm: Any) -> dict[str, Any]:
    """The optional keywords of an arm's submit and reservation: only the ones it has, so a backend that predates
    overlays or revisions keeps working."""
    extra: dict[str, Any] = {}
    if arm.overrides is not None:
        extra["overrides"] = arm.overrides
    if getattr(arm, "revision", None) is not None:
        extra["revision"] = arm.revision
    return extra


def order_slots(slots: Iterable[S], arms_in_spec_order: Sequence[str], shuffle_seed: int) -> list[S]:
    """The order to run slots in: block randomisation, deterministic for `shuffle_seed`.

    A block is one (seed, noise, repeat) combination holding every arm. The block order is shuffled with
    `random.Random(shuffle_seed)`, then the arm order inside each block with the same generator, so arms are
    spread over the whole run (time drift, rate limits and warm caches hit them evenly) and a stopped
    experiment has run a prefix of this order: mostly whole blocks, but with concurrency above 1 the last
    block may be partial. Same inputs, same order. When every block holds every arm, no arm appears
    more than `MAX_RUN_OF_SAME_ARM` times in a row (a block has each arm once, so a run can only span the
    last slot of one block and the first of the next). Every input slot appears exactly once; slots whose
    arm is not in `arms_in_spec_order` raise ValueError.
    """
    arms = list(arms_in_spec_order)
    blocks: dict[tuple[int, int, int], dict[str, S]] = {}
    for s in slots:
        if s.arm not in arms:
            raise ValueError(f"slot names arm {s.arm!r} missing from the spec's arms")
        blocks.setdefault((s.seed, s.noise, s.repeat), {})[s.arm] = s
    rng = random.Random(shuffle_seed)  # noqa: S311  # reproducible experiment order, not security
    keys = sorted(blocks)
    rng.shuffle(keys)
    ordered: list[S] = []
    for block in keys:
        shuffled = list(arms)  # shuffle every arm so the draw does not depend on which arms are still to run
        rng.shuffle(shuffled)
        ordered.extend(blocks[block][a] for a in shuffled if a in blocks[block])
    return ordered


@dataclass
class Progress:
    event: str  # submitted | finished | retried | abandoned | stopped
    slot: SlotKey | None  # None for `stopped`
    attempt: int | None  # the slot's latest attempt (from the store); None for `stopped`
    run_id: str | None
    done: int
    total: int
    in_flight: int
    queued: int
    reason: str | None = None  # the stop reason, for `stopped` (emitted once, when the scheduler stops)


@dataclass
class SchedulerResult:
    experiment_id: str
    status: str  # finished | stopped
    stop_reason: str | None
    # succeeded/failed/cancelled (agent endings), abandoned, planned (no run yet), in_flight (a live run), and
    # awaiting_retry (the latest run ended as an infrastructure loss and no retry is recorded yet)
    outcomes: dict[str, int] = field(default_factory=dict)
    attempts_used: int = 0  # the sum over slots of the attempt number reached
    retries: int = 0  # attempts beyond the first
    abandoned: list[SlotKey] = field(default_factory=list)
    spent_usd: float = 0.0  # reported cost where the provider gave one, else tokens x the arm's price


_Key = tuple[str, int, int, int]  # arm, seed, noise, repeat


def _tuple(slot: Any) -> _Key:
    return (slot.arm, slot.seed, slot.noise, slot.repeat)


def _latest(slots: Iterable[ExperimentSlot]) -> dict[_Key, ExperimentSlot]:
    latest: dict[_Key, ExperimentSlot] = {}
    for s in slots:
        k = _tuple(s)
        if k not in latest or s.attempt > latest[k].attempt:
            latest[k] = s
    return latest


class Scheduler:
    """Runs one experiment to the end, or until stopped. See the module docstring.

    `on_finished(slot, run)` is called when a slot's run ends with an agent ending. It is at-least-once: a
    resumed scheduler calls it again for finished slots it finds (a crash may have lost the first call), so
    make it idempotent. `on_progress(Progress)` is called after each step; an exception from it propagates
    out of `run()` and leaves the experiment `running`, which is how a crash looks to a resume.
    """

    def __init__(
        self,
        backend: ExperimentBackend,
        experiment_id: str,
        *,
        concurrency: int = 1,
        max_attempts: int = 3,
        poll_seconds: float = 1.0,
        sleep: Callable[[float], object] = time.sleep,
        on_finished: Callable[[ExperimentSlot, RunRecord], object] | None = None,
        on_progress: Callable[[Progress], object] | None = None,
    ):
        if concurrency < 1 or max_attempts < 1:
            raise ValueError("concurrency and max_attempts must be at least 1")
        self.backend, self.experiment_id = backend, experiment_id
        self.concurrency, self.max_attempts, self.poll_seconds = concurrency, max_attempts, poll_seconds
        self._sleep, self._on_finished, self._on_progress = sleep, on_finished, on_progress
        self._stop = threading.Event()
        self._stop_reason = "stopped_by_user"
        self._config_endings: dict[str, int] = {}
        self._lock = threading.Lock()

    def stop(self, reason: str = "stopped_by_user") -> None:
        """Thread-safe. `run()` submits nothing more and returns, with the experiment `stopped`. Runs already
        submitted keep going and are picked up by the next `run()`. A stop requested while `run()` is not
        executing is forgotten when `run()` starts (that is how the same object resumes)."""
        with self._lock:
            if not self._stop.is_set():
                self._stop_reason = reason
            self._stop.set()

    # --- the loop ---

    def run(self) -> SchedulerResult:
        with self._lock:
            self._stop.clear()
            self._stop_reason = "stopped_by_user"
        self._config_endings = {}
        record = self.backend.experiment(self.experiment_id)
        if record.status == "finished":
            raise SchedulerError("experiment_finished", f"Experiment {self.experiment_id} is finished.")
        spec = self.backend.spec(self.experiment_id)
        family = require_family(spec.task.family, spec._root)
        self._spec, self._family, self._tasks = spec, family, {}
        self._ceiling = record.ceiling_usd
        self._profiles = self.backend.arm_profiles(self.experiment_id)
        if self._ceiling is not None:
            unpriced = sorted(n for n, p in self._profiles.items() if price_kind(p) == "unknown")
            if unpriced:
                raise SchedulerError(
                    "price_unknown",
                    f"Experiment {self.experiment_id} has a ceiling of ${self._ceiling} but arms {unpriced} use "
                    "model profiles without pricing; add `pricing` to them or clear the ceiling.",
                )
        self.backend.set_status(self.experiment_id, "running", None)
        try:
            stop_reason = self._loop(record)
        except KeyboardInterrupt:
            stop_reason = "stopped_by_user"
        if stop_reason is None:
            self.backend.set_status(self.experiment_id, "finished", None)
        else:
            self.backend.set_status(self.experiment_id, "stopped", stop_reason)
            self._progress("stopped", None, None, stop_reason)
        return self._result("stopped" if stop_reason else "finished", stop_reason)

    def _loop(self, record: ExperimentRecord) -> str | None:
        """Returns None when every slot is done, else the stop reason."""
        latest = _latest(self.backend.slots(self.experiment_id))
        self._attempts_seen: dict[_Key, int] = {k: s.attempt for k, s in latest.items()}
        self._total = len(latest)
        self._done = 0
        arm_order = list(self._spec.arms)
        order = order_slots(list(latest.values()), arm_order, record.shuffle_seed)
        self._queue: deque[_Key] = deque()
        self._inflight: dict[_Key, str] = {}
        for s in order:
            k = _tuple(s)
            if s.state == "abandoned" and s.ending == "configuration" and s.run_id is not None:
                # Abandoned for a configuration ending: the owner has presumably fixed the cause, so plan it
                # again with a fresh attempt. (Abandoned for exhausted infrastructure attempts stays abandoned.)
                self._attempts_seen[k] = self.backend.add_attempt(self._key(k))
                self._queue.append(k)
            elif s.state == "abandoned":
                self._done += 1
            elif s.state == "planned" and s.run_id is None:
                self._queue.append(k)
            elif s.run_status in TERMINAL_STATUSES:
                self._settle(k, s.run_id)  # a run that ended while no scheduler was watching
            elif s.run_id is not None:
                self._inflight[k] = s.run_id
        while True:
            while self._queue and len(self._inflight) < self.concurrency and not self._stop.is_set():
                refused = self._submit(self._queue.popleft())
                if refused:
                    return refused
            if self._stop.is_set():
                return self._stop_reason
            if not self._inflight and not self._queue:
                return None
            self._sleep(self.poll_seconds)
            if self._stop.is_set():
                return self._stop_reason
            for k, run_id in list(self._inflight.items()):
                run = self.backend.run(run_id)
                if run is not None and run.status in TERMINAL_STATUSES:
                    del self._inflight[k]
                    self._finish(k, run)
            # Someone else (another client, the API) may have stopped the experiment: stop submitting.
            remote = self.backend.experiment(self.experiment_id)
            if remote.status == "stopped":
                return remote.stop_reason or "stopped_by_user"

    def _key(self, k: _Key) -> SlotKey:
        return SlotKey(experiment_id=self.experiment_id, arm=k[0], seed=k[1], noise=k[2], repeat=k[3])

    def _progress(self, event: str, k: _Key | None, run_id: str | None, reason: str | None = None) -> None:
        if self._on_progress is not None:
            self._on_progress(
                Progress(
                    event,
                    self._key(k) if k else None,
                    self._attempts_seen.get(k) if k else None,
                    run_id,
                    self._done,
                    self._total,
                    len(self._inflight),
                    len(self._queue),
                    reason,
                )
            )

    def _instruction(self, seed: int, noise: int) -> str:
        if (seed, noise) not in self._tasks:
            self._tasks[(seed, noise)] = self._family.render_task(self._family.sample(seed, noise))
        return self._tasks[(seed, noise)]

    def _submit(self, k: _Key) -> str | None:
        """Submit one queued slot. Returns a stop reason if the experiment cannot go on."""
        key = self._key(k)
        if self._over_ceiling(k):
            self._queue.appendleft(k)  # still planned: raising the ceiling and resuming submits it
            return "ceiling"
        try:
            arm = self._spec.arms[k[0]]
            # An overlay goes as a keyword only when the arm has one: a backend without overrides keeps working.
            extra = _arm_extras(arm)
            run_id = self.backend.submit(
                arm.agent, self._instruction(k[1], k[2]), self._spec.budget_per_run, key, **extra
            )
        except SubmitRefused as exc:
            if exc.code != "slot_taken":
                self._queue.appendleft(k)  # still planned: a later resume submits it
                return exc.code
            # Someone else (a racing scheduler) filled the slot: follow its run.
            slot = _latest(self.backend.slots(self.experiment_id)).get(k)
            if slot is not None and slot.run_id is not None and slot.state == "submitted":
                self._inflight[k] = slot.run_id
            else:
                self._done += 1  # abandoned elsewhere
            return None
        self._inflight[k] = run_id
        self._progress("submitted", k, run_id)
        return None

    def _over_ceiling(self, k: _Key) -> bool:
        """Would submitting this slot's run risk passing the ceiling? Spent, plus the unsettled runs'
        reservations at their arm's dearer price, plus this run's own reservation the same way. An unsettled
        run's spend so far is in both terms: that is conservative on purpose."""
        if self._ceiling is None:
            return False
        spend = self.backend.spend(self.experiment_id)
        committed = spend.spent_usd + sum(
            reservation_usd(tokens, self._profiles[arm]) for arm, tokens in spend.reserved_by_arm.items()
        )
        arm = self._spec.arms[k[0]]
        extra = _arm_extras(arm)
        reserve = self.backend.reservation(arm.agent, self._instruction(k[1], k[2]), self._spec.budget_per_run, **extra)
        return committed + reservation_usd(reserve, self._profiles[k[0]]) > self._ceiling

    def _settle(self, k: _Key, run_id: str | None) -> None:
        """A run found finished at start: decide as if we had just seen it end."""
        run = self.backend.run(run_id) if run_id else None
        if run is not None and run.status in TERMINAL_STATUSES:
            self._finish(k, run)
        elif run_id:
            self._inflight[k] = run_id

    def _finish(self, k: _Key, run: RunRecord) -> None:
        slot = next((s for s in self.backend.slots(self.experiment_id) if _tuple(s) == k and s.run_id == run.id), None)
        if slot is None:
            raise SchedulerError(
                "slot_missing", f"Run {run.id} has no slot {k} in experiment {self.experiment_id}; the store changed."
            )
        self._attempts_seen[k] = slot.attempt
        if run.ending == "configuration":
            # The same inputs fail the same way: abandon the slot, and stop once two slots agree on the cause.
            self.backend.abandon(self._key(k))
            self._done += 1
            self._progress("abandoned", k, run.id)
            cause = run.terminal_reason or "configuration"
            self._config_endings[cause] = self._config_endings.get(cause, 0) + 1
            if self._config_endings[cause] >= CONFIG_STOP_AFTER:
                self.stop(cause)
            return
        if run.ending == "infrastructure":
            if slot.attempt < self.max_attempts:
                self._attempts_seen[k] = self.backend.add_attempt(self._key(k))
                self._queue.appendleft(k)  # the retry goes first, not to the end
                self._progress("retried", k, run.id)
            else:
                self.backend.abandon(self._key(k))
                self._done += 1
                self._progress("abandoned", k, run.id)
            return
        self._done += 1
        if self._on_finished is not None:
            self._on_finished(slot, run)
        self._progress("finished", k, run.id)

    def _result(self, status: str, stop_reason: str | None) -> SchedulerResult:
        outcomes = dict.fromkeys(
            ("succeeded", "failed", "cancelled", "abandoned", "in_flight", "awaiting_retry", "planned"), 0
        )
        result = SchedulerResult(
            self.experiment_id,
            status,
            stop_reason,
            outcomes,
            spent_usd=self.backend.spend(self.experiment_id).spent_usd,
        )
        for k, s in _latest(self.backend.slots(self.experiment_id)).items():
            result.attempts_used += s.attempt
            result.retries += s.attempt - 1
            if s.state == "abandoned":
                outcomes["abandoned"] += 1
                result.abandoned.append(self._key(k))
            elif s.state == "planned":
                outcomes["planned"] += 1
            elif s.run_status in TERMINAL_STATUSES and not is_loss(s.ending):
                outcomes[s.run_status] += 1
            elif s.run_status in TERMINAL_STATUSES:
                outcomes["awaiting_retry"] += 1  # an infrastructure loss with no new attempt yet
            else:
                outcomes["in_flight"] += 1
        return result


__all__ = [
    "CONFIG_STOP_AFTER",
    "MAX_RUN_OF_SAME_ARM",
    "ExperimentBackend",
    "LocalBackend",
    "Progress",
    "Scheduler",
    "SchedulerError",
    "SchedulerResult",
    "SubmitRefused",
    "order_slots",
]
