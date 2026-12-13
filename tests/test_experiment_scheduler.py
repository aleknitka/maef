"""Experiment scheduler (phase 3.3): block order, the run loop, retries, resume and the store fixes."""

import threading
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from maef_api.adapters.base import ModelResponse
from maef_api.adapters.http import ModelHTTPError
from maef_api.channel import LocalChannel
from maef_api.definitions import compute_definition_digest
from maef_api.experiments import ExperimentSpec, plan_runs
from maef_api.experiments.run import (
    MAX_RUN_OF_SAME_ARM,
    LocalBackend,
    Scheduler,
    SchedulerError,
    order_slots,
)
from maef_api.ledger import AdmissionError, Ledger
from maef_api.models import AgentDefinition, SlotKey
from maef_api.runs import Runs
from maef_api.variants import overrides_bytes
from maef_api.worker import Worker
from test_experiment_store import admit, create, key
from test_run_execution import definition

AGENTS = {"a": "analyst-a", "b": "analyst-b"}


def spec_data(**over) -> dict:
    data = {
        "schema_version": "maef.dev/v1alpha1",
        "id": "sched",
        "question": "Does B beat A?",
        "arms": {name: {"agent": ref} for name, ref in AGENTS.items()},
        "task": {"family": "bowling", "noise_levels": [0], "seeds": [1, 2]},
        "repeats": 2,
        "metrics": ["accuracy"],
    }
    return {**data, **over}


class ScriptedAdapter:
    """Answers every call; `fail(n)` says whether the n-th call (1-based) raises."""

    def __init__(self):
        self.calls = 0
        self.fail = lambda n: False
        self.error: Exception | None = None

    def converse(self, **kwargs):
        self.calls += 1
        if self.fail(self.calls):
            raise self.error or ConnectionError("endpoint down")
        return ModelResponse(text="answer", tool_calls=(), stop_reason="end_turn", input_tokens=7, output_tokens=5)


class Env:
    def __init__(self, tmp_path):
        self.ledger = Ledger(tmp_path / "sched.db")
        self.ledger.ensure_account("default", 500_000_000)
        pinned_for = {}

        def resolve(ref, revision=None, overrides=None):
            if overrides is not None:  # an arm's overlay: pinned with its canonical bytes, digested with them
                d = resolve(ref)
                data = overrides_bytes(overrides)
                return d.model_copy(
                    update={
                        "overrides_bytes": data,
                        "definition_digest": compute_definition_digest(d.definition_bytes, d.files, None, None, data),
                    }
                )
            if ref not in pinned_for:
                d = definition(dirty=True)
                d = d.model_copy(update={"agent": d.agent.model_copy(update={"id": ref})})
                pinned_for[ref] = d.model_copy(
                    update={"definition_digest": compute_definition_digest(d.definition_bytes, d.files)}
                )
            return pinned_for[ref]

        agents = SimpleNamespace(
            get_agent=lambda ref: AgentDefinition(
                schema_version="maef.dev/v1alpha1", id=ref, version="0.1.0", display_name="R", description="d"
            )
        )
        definitions = SimpleNamespace(agents=agents, resolve=resolve)
        self.runs = Runs(definitions, self.ledger, execution_enabled=lambda: True, allow_dirty=lambda: True)  # ty: ignore[invalid-argument-type]
        self.adapter = ScriptedAdapter()
        self.worker = Worker(LocalChannel(self.ledger), lambda profile: self.adapter, worker_id="w1")
        self.backend = LocalBackend(self.ledger, self.runs)

    def drain(self) -> int:
        n = 0
        while self.worker.run_once():
            n += 1
        return n

    def experiment(self, **over) -> str:
        spec = ExperimentSpec.model_validate(spec_data(**over))
        arms = {n: {"agent": a.agent, "fingerprint": "f", "definition_digest": "d", "profile_digest": "p"}
                for n, a in spec.arms.items()}  # fmt: skip
        return self.ledger.create_experiment(
            spec,
            yaml.safe_dump(spec_data(**over)).encode(),
            arms=arms,
            planned=plan_runs(spec),
            git_rev=None,
            created_by="t",
            shuffle_seed=7,
        )

    def scheduler(self, experiment_id, backend=None, **kw) -> Scheduler:
        kw.setdefault("sleep", lambda s: self.drain())
        return Scheduler(backend or self.backend, experiment_id, **kw)

    def succeeded_slots(self, experiment_id) -> list[tuple]:
        return [
            (s.arm, s.seed, s.noise, s.repeat)
            for s in self.ledger.experiment_slots(experiment_id)
            if s.run_status == "succeeded"
        ]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def plan_keys(exp_id, env_, **over) -> set[tuple]:
    return {(p.arm, p.seed, p.noise, p.repeat) for p in plan_runs(ExperimentSpec.model_validate(spec_data(**over)))}


# --- order_slots ---


@dataclass(frozen=True)
class Slot:
    arm: str
    seed: int
    noise: int
    repeat: int


def grid(arms=("a", "b"), seeds=4, noises=2, repeats=2) -> list[Slot]:
    return [Slot(a, s, n, r) for s in range(seeds) for n in range(noises) for r in range(1, repeats + 1) for a in arms]


def longest_run(ordered) -> int:
    best = run = 0
    last = None
    for s in ordered:
        run = run + 1 if s.arm == last else 1
        last = s.arm
        best = max(best, run)
    return best


def test_order_is_deterministic_per_seed_and_differs_between_seeds():
    slots = grid()
    arms = ["a", "b"]
    assert order_slots(slots, arms, 1) == order_slots(list(reversed(slots)), arms, 1)
    orders = {tuple(order_slots(slots, arms, seed)) for seed in range(6)}
    assert len(orders) > 1


def test_order_keeps_blocks_together_and_every_slot_once():
    slots = grid(arms=("a", "b", "c"))
    ordered = order_slots(slots, ["a", "b", "c"], 3)
    assert sorted(ordered, key=repr) == sorted(slots, key=repr)
    blocks = [{(s.seed, s.noise, s.repeat) for s in ordered[i : i + 3]} for i in range(0, len(ordered), 3)]
    assert all(len(b) == 1 for b in blocks)


def test_order_refuses_an_arm_the_spec_does_not_have():
    with pytest.raises(ValueError, match="zzz"):
        order_slots([Slot("zzz", 1, 0, 1)], ["a", "b"], 1)


@settings(max_examples=60, deadline=None)
@given(
    seed=st.integers(0, 2**31 - 1),
    arm_count=st.integers(2, 4),
    seeds=st.integers(1, 6),
    repeats=st.integers(1, 3),
)
def test_no_arm_runs_more_than_twice_in_a_row(seed, arm_count, seeds, repeats):
    arms = [f"arm{i}" for i in range(arm_count)]
    slots = grid(arms=arms, seeds=seeds, noises=2, repeats=repeats)
    ordered = order_slots(slots, arms, seed)
    assert len(ordered) == len(set(ordered)) == len(slots)
    assert longest_run(ordered) <= MAX_RUN_OF_SAME_ARM


# --- the scheduler ---


def test_experiment_runs_to_the_end(env):
    exp_id = env.experiment()
    finished = []
    progress = []
    result = env.scheduler(
        exp_id, on_finished=lambda slot, run: finished.append((slot.arm, slot.seed, slot.repeat, run.id)),
        on_progress=progress.append,
    ).run()  # fmt: skip
    assert result.status == "finished" and result.stop_reason is None
    assert result.outcomes["succeeded"] == 8 and result.retries == 0 and result.abandoned == []
    record = env.ledger.get_experiment(exp_id)
    assert record.status == "finished"
    assert record.counts["succeeded"] == 8 and record.counts["in_flight"] == 0
    assert sorted(env.succeeded_slots(exp_id)) == sorted(plan_keys(exp_id, env))
    assert len(finished) == 8 and len({f[:3] for f in finished}) == 8
    assert [p.event for p in progress].count("submitted") == 8
    assert progress[-1].done == progress[-1].total == 8
    runs = [s for s in env.ledger.experiment_slots(exp_id)]
    assert {env.ledger.get(s.run_id).agent_id for s in runs if s.arm == "b"} == {"analyst-b"}


def test_an_infrastructure_loss_is_retried_as_the_next_attempt(env):
    exp_id = env.experiment()
    env.adapter.fail = lambda n: n == 1
    events = []
    result = env.scheduler(exp_id, on_progress=lambda p: events.append((p.event, p.attempt))).run()
    assert result.status == "finished" and result.retries == 1 and result.attempts_used == 9
    rows = env.ledger.experiment_slots(exp_id)
    lost = [s for s in rows if s.ending == "infrastructure"]
    assert len(lost) == 1 and lost[0].attempt == 1
    retry = next(
        s
        for s in rows
        if (s.arm, s.seed, s.noise, s.repeat) == (lost[0].arm, lost[0].seed, 0, lost[0].repeat) and s.attempt == 2
    )
    assert retry.run_status == "succeeded"
    assert sorted(env.succeeded_slots(exp_id)) == sorted(plan_keys(exp_id, env))
    # the retry goes to the front: it is the very next submission
    assert [e for e in events if e[0] in ("retried", "submitted")][:3] == [
        ("submitted", 1),
        ("retried", 2),
        ("submitted", 2),
    ]
    assert env.ledger.get_experiment(exp_id).counts["infrastructure_loss"] == 0  # attempt 1 is not the latest


def test_slots_are_abandoned_after_max_attempts(env):
    exp_id = env.experiment()
    env.adapter.fail = lambda n: True
    result = env.scheduler(exp_id, max_attempts=2).run()
    assert result.status == "finished"
    assert result.outcomes["abandoned"] == 8 and len(result.abandoned) == 8
    assert result.attempts_used == 16 and env.adapter.calls == 16
    record = env.ledger.get_experiment(exp_id)
    assert record.status == "finished"
    assert record.counts["abandoned"] == 8
    assert record.counts["infrastructure_loss"] == 0 and record.counts["failed"] == 0  # the counts fix
    assert env.succeeded_slots(exp_id) == []


class ReasonBackend:
    """The local backend, except that every run it reports ended with `reason_of(run)`."""

    def __init__(self, inner, reason_of):
        self._inner, self._reason_of = inner, reason_of

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def run(self, run_id):
        run = self._inner.run(run_id)
        if run is None or run.status != "succeeded":
            return run
        return run.model_copy(update={"status": "failed", "terminal_reason": self._reason_of(run)})


CONFIGURATION_ENDINGS = [
    "sandbox_unavailable",
    "definition_mismatch",
    "network_not_permitted",
    "setup_error:RuntimeError",
    "setting_rejected",
    "provider_auth_failed",
]


@pytest.mark.parametrize("cause", CONFIGURATION_ENDINGS)
def test_a_configuration_ending_is_never_retried(env, cause):
    exp_id = env.experiment(repeats=1)  # four slots
    # only the first run it sees ends with the cause; one such ending is below the stop threshold
    seen = []
    backend = ReasonBackend(
        env.backend, lambda run: cause if not seen.append(run.id) and len(seen) == 1 else "completed"
    )
    result = env.scheduler(exp_id, backend=backend, max_attempts=3).run()
    assert result.status == "finished" and result.retries == 0
    assert len(result.abandoned) == 1 and result.outcomes["abandoned"] == 1
    assert max(s.attempt for s in env.ledger.experiment_slots(exp_id)) == 1


def test_two_identical_configuration_endings_stop_the_experiment(env):
    exp_id = env.experiment()
    events = []
    backend = ReasonBackend(env.backend, lambda run: "sandbox_unavailable")
    result = env.scheduler(exp_id, backend=backend, on_progress=events.append).run()
    assert result.status == "stopped" and result.stop_reason == "sandbox_unavailable"
    assert result.outcomes["abandoned"] == 2 and result.outcomes["planned"] == 6  # the rest never submitted
    assert [e.event for e in events].count("submitted") == 2 and result.retries == 0
    record = env.ledger.get_experiment(exp_id)
    assert (record.status, record.stop_reason) == ("stopped", "sandbox_unavailable")


def test_different_configuration_endings_do_not_stop_the_experiment(env):
    exp_id = env.experiment(repeats=1)
    causes = iter(["sandbox_unavailable", "provider_auth_failed", "completed", "completed"])
    backend = ReasonBackend(env.backend, lambda run: next(causes))
    result = env.scheduler(exp_id, backend=backend).run()
    assert result.status == "finished" and result.outcomes["abandoned"] == 2


def test_the_stop_line_carries_the_hint(env):
    from maef_api.endings import CONFIGURATION_HINTS
    from maef_api.experiments.drive import progress_line
    from maef_api.experiments.run import Progress

    line = progress_line(Progress("stopped", None, None, None, 0, 8, 0, 6, "sandbox_unavailable"))
    assert line == f"stopped: sandbox_unavailable: {CONFIGURATION_HINTS['sandbox_unavailable']}"
    assert progress_line(Progress("stopped", None, None, None, 0, 8, 0, 6, "ceiling")) == "stopped: ceiling"


def test_resume_after_a_configuration_stop_plans_the_abandoned_slots_again(env):
    exp_id = env.experiment()
    env.adapter.fail = lambda n: n <= 2  # a real 401 on the first two runs: two identical configuration endings
    env.adapter.error = ModelHTTPError(401, "http_error")
    first = env.scheduler(exp_id).run()
    assert first.status == "stopped" and first.stop_reason == "provider_auth_failed"
    assert first.outcomes["abandoned"] == 2 and first.outcomes["planned"] == 6
    # the key is fixed: the resume gives the two abandoned slots a fresh attempt, and all eight succeed
    env.adapter.fail = lambda n: False
    result = env.scheduler(exp_id).run()
    assert result.status == "finished" and result.outcomes["abandoned"] == 0 and result.outcomes["succeeded"] == 8
    assert result.retries == 2 and sorted(env.succeeded_slots(exp_id)) == sorted(plan_keys(exp_id, env))


def test_resume_stops_again_when_the_cause_is_not_fixed(env):
    exp_id = env.experiment()
    env.adapter.fail = lambda n: True
    env.adapter.error = ModelHTTPError(401, "http_error")
    assert env.scheduler(exp_id).run().stop_reason == "provider_auth_failed"
    again = env.scheduler(exp_id).run()
    assert again.status == "stopped" and again.stop_reason == "provider_auth_failed"
    assert again.outcomes["abandoned"] == 2 and again.retries == 2  # a fresh attempt each, struck out again


def test_infrastructure_abandoned_slots_stay_abandoned_on_resume(env):
    exp_id = env.experiment(repeats=1)
    env.adapter.fail = lambda n: n <= 2  # one slot loses both of its attempts
    sched = env.scheduler(exp_id, max_attempts=2)
    sched._on_progress = lambda p: sched.stop() if p.event == "abandoned" else None
    assert sched.run().status == "stopped"
    env.adapter.fail = lambda n: False
    result = env.scheduler(exp_id, max_attempts=2).run()
    assert result.status == "finished" and result.outcomes["abandoned"] == 1 and result.outcomes["succeeded"] == 3


def test_worker_lost_and_provider_error_still_retry(env):
    from maef_api.endings import CONFIGURATION_REASONS, ending_of

    for cause in ("worker_lost", "provider_error", "provider_mismatch"):
        assert ending_of(cause) == "infrastructure" and cause not in CONFIGURATION_REASONS
    exp_id = env.experiment(repeats=1)
    env.adapter.fail = lambda n: n <= 2  # a real provider_error on the first two calls
    result = env.scheduler(exp_id, max_attempts=3).run()
    assert result.status == "finished" and result.retries == 2 and result.outcomes["abandoned"] == 0


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "provider_auth_failed"),
        (403, "provider_auth_failed"),
        (400, "provider_auth_failed"),
        (500, "provider_error"),
    ],
)
def test_a_model_http_failure_is_classified(env, status, reason):
    exp_id = env.experiment(repeats=1)
    env.adapter.fail = lambda n: n == 1
    env.adapter.error = ModelHTTPError(status, "http_error")
    env.scheduler(exp_id, max_attempts=1).run()
    first = next(s for s in env.ledger.experiment_slots(exp_id) if s.attempt == 1 and s.run_status == "failed")
    run = env.ledger.get(first.run_id)
    assert run.terminal_reason == reason
    assert run.ending == ("configuration" if reason == "provider_auth_failed" else "infrastructure")


class Crash(Exception):
    pass


def test_kill_and_resume_fills_the_plan_exactly(env):
    exp_id = env.experiment()
    submitted = []

    def crash_after_three(p):
        if p.event == "submitted":
            submitted.append(p.slot)
            if len(submitted) == 3:
                raise Crash

    with pytest.raises(Crash):
        env.scheduler(exp_id, concurrency=3, on_progress=crash_after_three, sleep=lambda s: None).run()
    assert env.ledger.get_experiment(exp_id).status == "running"
    assert env.ledger.get_experiment(exp_id).counts["in_flight"] == 3
    assert env.worker.run_once()  # one run ends while no scheduler is watching

    finished = []
    result = env.scheduler(
        exp_id, concurrency=2, on_finished=lambda s, r: finished.append((s.arm, s.seed, s.repeat))
    ).run()
    assert result.status == "finished" and result.retries == 0
    done = env.succeeded_slots(exp_id)
    assert sorted(done) == sorted(plan_keys(exp_id, env)) and len(done) == len(set(done)) == 8
    assert len(finished) == 8  # the run that ended unwatched was reported by the resume
    assert env.adapter.calls == 8


def test_stop_then_resume(env):
    exp_id = env.experiment()
    holder = []

    def stop_after_two(p):
        if p.event == "submitted" and p.in_flight == 2:
            holder[0].stop("budget_pause")

    first = env.scheduler(exp_id, concurrency=2, on_progress=stop_after_two, sleep=lambda s: None)
    holder.append(first)
    stopped = first.run()
    assert stopped.status == "stopped" and stopped.stop_reason == "budget_pause"
    record = env.ledger.get_experiment(exp_id)
    assert (record.status, record.stop_reason) == ("stopped", "budget_pause")
    assert record.counts["in_flight"] == 2 and record.counts["planned"] == 6

    result = env.scheduler(exp_id, concurrency=2).run()
    assert result.status == "finished"
    assert sorted(env.succeeded_slots(exp_id)) == sorted(plan_keys(exp_id, env))


def test_keyboard_interrupt_stops(env):
    exp_id = env.experiment()

    def interrupt(seconds):
        raise KeyboardInterrupt

    result = env.scheduler(exp_id, sleep=interrupt).run()
    assert result.status == "stopped" and result.stop_reason == "stopped_by_user"
    assert env.ledger.get_experiment(exp_id).status == "stopped"


def test_stop_is_thread_safe_and_idempotent(env):
    exp_id = env.experiment()
    holder = []

    def stop_from_threads(seconds):
        threads = [threading.Thread(target=holder[0].stop, args=(f"r{i}",)) for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]

    sched = env.scheduler(exp_id, sleep=stop_from_threads)
    holder.append(sched)
    result = sched.run()
    assert result.status == "stopped" and result.stop_reason.startswith("r")


def test_the_same_scheduler_resumes_after_stop(env):
    exp_id = env.experiment()
    sched = env.scheduler(exp_id, concurrency=2)
    sched._on_progress = lambda p: sched.stop() if p.event == "submitted" and p.in_flight == 2 else None
    assert sched.run().status == "stopped"
    sched._on_progress = None
    result = sched.run()
    assert result.status == "finished"
    assert sorted(env.succeeded_slots(exp_id)) == sorted(plan_keys(exp_id, env))


def test_a_stopped_event_is_emitted_once_with_the_reason(env):
    exp_id = env.experiment()
    events = []
    sched = env.scheduler(exp_id, on_progress=events.append)
    sched._sleep = lambda s: sched.stop("pause")
    sched.run()
    stopped = [e for e in events if e.event == "stopped"]
    assert len(stopped) == 1 and stopped[0].reason == "pause" and stopped[0].slot is None
    assert events[-1] is stopped[0]
    done = env.scheduler(env.experiment(), on_progress=events.append).run()
    assert done.status == "finished" and len([e for e in events if e.event == "stopped"]) == 1


def test_progress_reports_the_stored_attempt_after_a_resume(env):
    exp_id = env.experiment()
    env.adapter.fail = lambda n: n == 1
    holder = []
    first = env.scheduler(exp_id, on_progress=lambda p: holder[0].stop() if p.event == "retried" else None)
    holder.append(first)
    assert first.run().status == "stopped"
    seen = []
    env.scheduler(exp_id, on_progress=seen.append).run()
    submitted = [p for p in seen if p.event == "submitted"]
    assert submitted[0].attempt == 2  # the resumed attempt-2 slot
    assert all(p.attempt == 1 for p in submitted[1:])


def test_a_loss_with_no_retry_yet_is_awaiting_retry(env):
    exp_id = env.experiment()
    env.adapter.fail = lambda n: True

    def drain_then_interrupt(seconds):
        env.drain()
        raise KeyboardInterrupt

    result = env.scheduler(exp_id, sleep=drain_then_interrupt).run()
    assert result.status == "stopped"
    assert result.outcomes["awaiting_retry"] == 1 and result.outcomes["in_flight"] == 0
    assert result.outcomes["planned"] == 7


def test_a_missing_slot_is_a_named_error(env):
    exp_id = env.experiment()

    class Vanishing(Recording):
        calls = 0

        def slots(self, experiment_id):
            self.calls += 1
            return self.inner.slots(experiment_id) if self.calls == 1 else []

    with pytest.raises(SchedulerError) as err:
        env.scheduler(exp_id, Vanishing(env.backend)).run()
    assert err.value.code == "slot_missing"


class Recording:
    """Wraps a backend and records the most runs ever in flight."""

    def __init__(self, inner):
        self.inner, self.live, self.peak = inner, set(), 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def submit(self, *args):
        run_id = self.inner.submit(*args)
        self.live.add(run_id)
        self.peak = max(self.peak, len(self.live))
        return run_id

    def run(self, run_id):
        run = self.inner.run(run_id)
        if run is not None and run.status in ("succeeded", "failed", "cancelled"):
            self.live.discard(run_id)
        return run


@pytest.mark.parametrize("concurrency", [1, 2])
def test_concurrency_bounds_the_runs_in_flight(env, concurrency):
    exp_id = env.experiment()
    backend = Recording(env.backend)
    result = env.scheduler(exp_id, backend, concurrency=concurrency).run()
    assert result.status == "finished"
    assert backend.peak == concurrency


def test_a_finished_experiment_cannot_be_resumed(env):
    exp_id = env.experiment()
    env.scheduler(exp_id).run()
    with pytest.raises(SchedulerError) as err:
        env.scheduler(exp_id).run()
    assert err.value.code == "experiment_finished"
    with pytest.raises(AdmissionError) as err2:
        env.ledger.set_experiment_status(exp_id, "running")
    assert err2.value.code == "experiment_finished"


def test_override_arms_are_submitted_with_their_overlay(env):
    exp_id = env.experiment(
        arms={"a": {"agent": "analyst-a"}, "b": {"agent": "analyst-b", "overrides": {"instructions": "x"}}}
    )
    sched = env.scheduler(exp_id, concurrency=100)
    sched._on_progress = lambda p: sched.stop() if p.queued == 0 else None
    sched.run()
    seen = {}
    while (lease := env.ledger.claim("w", 60, 0.0)) is not None:
        slot = lease.task.pinned
        seen.setdefault(slot.agent.id, set()).add(slot.overrides_bytes)
    assert seen == {"analyst-a": {b""}, "analyst-b": {b'{"instructions":"x"}'}}


def test_a_taken_slot_is_followed_not_failed(env):
    exp_id = env.experiment()
    first = env.backend.slots(exp_id)[0]
    racing = SlotKey(experiment_id=exp_id, arm=first.arm, seed=first.seed, noise=first.noise, repeat=first.repeat)
    run_id = env.backend.submit(AGENTS[first.arm], "task", None, racing)  # another scheduler got there first
    result = env.scheduler(exp_id).run()
    assert result.status == "finished"
    assert env.ledger.get(run_id).status == "succeeded"
    assert sorted(env.succeeded_slots(exp_id)) == sorted(plan_keys(exp_id, env))
    assert env.adapter.calls == 8


def test_an_admission_refusal_stops_the_experiment_with_its_code(env):
    exp_id = env.experiment()
    with env.ledger.connect() as conn:
        conn.execute("UPDATE budget_accounts SET limit_tokens=1 WHERE id='default'")
    result = env.scheduler(exp_id).run()
    assert result.status == "stopped" and result.stop_reason == "insufficient_budget"
    record = env.ledger.get_experiment(exp_id)
    assert (record.status, record.stop_reason) == ("stopped", "insufficient_budget")
    assert record.counts["planned"] == 8


# --- the store fixes (3.2 review) ---


@pytest.fixture
def store(ledger_target):
    s = Ledger(ledger_target("sched-store.db"))
    s.ensure_account("default", 10_000_000)
    return s


def test_finished_is_terminal(store):
    exp_id = create(store)
    store.set_experiment_status(exp_id, "finished")
    store.set_experiment_status(exp_id, "finished")  # idempotent
    for status in ("running", "stopped", "planned"):
        with pytest.raises(AdmissionError) as err:
            store.set_experiment_status(exp_id, status, "x")
        assert err.value.code == "experiment_finished"
    assert store.get_experiment(exp_id).status == "finished"


def test_abandon_is_refused_once_finished(store):
    exp_id = create(store)
    store.set_experiment_status(exp_id, "finished")
    with pytest.raises(AdmissionError) as err:
        store.abandon_slot(key(exp_id))
    assert err.value.code == "experiment_finished"
    assert store.get_experiment(exp_id).counts["abandoned"] == 0


def test_an_abandoned_slot_counts_only_as_abandoned(store):
    exp_id = create(store)
    slot = key(exp_id)
    run_id = admit(store, slot)
    store.settle(run_id, tokens_used=0, status="failed", terminal_reason="worker_lost")
    assert store.get_experiment(exp_id).counts["infrastructure_loss"] == 1
    store.abandon_slot(slot)
    counts = store.get_experiment(exp_id).counts
    assert (counts["abandoned"], counts["infrastructure_loss"], counts["failed"], counts["submitted"]) == (1, 0, 0, 0)
