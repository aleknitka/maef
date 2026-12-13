"""Experiment store (phase 3.2): experiments, their planned slots, and the runs that fill them."""

import hashlib
import json
import sqlite3
import time

import pytest

from maef_api.experiments import ExperimentSpec, plan_runs
from maef_api.ledger import MIGRATIONS, AdmissionError, Ledger, _split
from maef_api.models import Budget, SlotKey
from test_ledger import definition

BUDGET = Budget(max_tokens=400_000, max_turns=1)
SPEC_YAML = b"id: agents-ab\nquestion: Does B beat A?\n"


def make_spec(**over) -> ExperimentSpec:
    data = {
        "schema_version": "maef.dev/v1alpha1",
        "id": "agents-ab",
        "question": "Does B beat A?",
        "arms": {"a": {"agent": "research-analyst"}, "b": {"agent": "research-analyst@tight"}},
        "task": {"family": "arith", "noise_levels": [0, 1], "seeds": [1, 2]},
        "repeats": 2,
        "metrics": ["accuracy"],
        "ceiling_usd": 5.0,
        "splits": {"dev": [1], "test": [2]},
    }
    return ExperimentSpec.model_validate({**data, **over})


ARMS = {
    "a": {"agent": "research-analyst", "fingerprint": "f" * 8, "definition_digest": "d1", "profile_digest": "p1"},
    "b": {"agent": "research-analyst@tight", "fingerprint": "g" * 8, "definition_digest": "d2", "profile_digest": "p1"},
}


@pytest.fixture
def store(ledger_target):
    s = Ledger(ledger_target("exp.db"))
    s.ensure_account("default", 10_000_000)
    return s


def create(store, **kw) -> str:
    spec = make_spec()
    return store.create_experiment(
        spec, SPEC_YAML, arms=ARMS, planned=plan_runs(spec), git_rev="abc", created_by="tester", **kw
    )


def key(experiment_id, arm="a", seed=1, noise=0, repeat=1) -> SlotKey:
    return SlotKey(experiment_id=experiment_id, arm=arm, seed=seed, noise=noise, repeat=repeat)


def admit(store, slot=None, variant=None):
    pinned = definition().model_copy(update={"variant": variant})
    return store.admit(pinned, BUDGET, prompt_bytes=105, instruction="Q?", slot=slot)


def reserved(store) -> int:
    return store.account("default")["reserved_tokens"]


def test_create_round_trips(store):
    spec = make_spec()
    plan = plan_runs(spec)
    exp_id = create(store, shuffle_seed=1234)
    time.sleep(0.01)  # created_at has millisecond resolution
    other = create(store)
    assert exp_id.startswith("agents-ab-") and len(exp_id) == len("agents-ab-") + 12
    assert exp_id != other

    record = store.get_experiment(exp_id)
    assert record is not None
    assert (record.spec_id, record.question, record.status, record.stop_reason) == (
        "agents-ab",
        "Does B beat A?",
        "planned",
        None,
    )
    assert (record.git_rev, record.created_by, record.shuffle_seed, record.ceiling_usd) == ("abc", "tester", 1234, 5.0)
    assert record.spec_digest == hashlib.sha256(SPEC_YAML).hexdigest()
    assert record.arms == ARMS
    assert record.counts["planned"] == len(plan) == 16
    assert record.counts["submitted"] == 0
    assert store.experiment_spec(exp_id) == SPEC_YAML
    assert store.experiment_spec("nope") is None
    assert store.get_experiment("nope") is None
    assert isinstance(store.get_experiment(other).shuffle_seed, int)

    assert {e.id for e in store.list_experiments()} == {exp_id, other}
    assert store.list_experiments()[0].id == other  # newest first

    slots = store.experiment_slots(exp_id)
    assert len(slots) == len(plan)
    assert all(s.attempt == 1 and s.state == "planned" and s.run_id is None for s in slots)
    assert [(s.seed, s.noise, s.repeat, s.arm) for s in slots] == sorted(
        (s.seed, s.noise, s.repeat, s.arm) for s in slots
    )
    assert {s.split for s in slots if s.seed == 1} == {"dev"}
    assert store.experiment_slots("nope") == []


def test_create_rejects_a_plan_naming_an_unknown_arm(store):
    spec = make_spec()
    with pytest.raises(ValueError):
        store.create_experiment(
            spec, SPEC_YAML, arms={"a": ARMS["a"]}, planned=plan_runs(spec), git_rev=None, created_by="t"
        )
    assert store.list_experiments() == []


def test_admit_links_run_and_slot(store):
    exp_id = create(store)
    slot = key(exp_id, "b", seed=2, noise=1, repeat=2)
    run_id = admit(store, slot, variant="tight")
    detail = store.get(run_id)
    assert detail.experiment is not None
    assert detail.experiment.model_dump() == {
        "id": exp_id,
        "arm": "b",
        "seed": 2,
        "noise": 1,
        "repeat": 2,
        "attempt": 1,
    }
    assert detail.events[0].payload["experiment"]["arm"] == "b"
    assert [r.experiment for r in store.list()] == [detail.experiment]
    (linked,) = [s for s in store.experiment_slots(exp_id) if s.run_id]
    assert (linked.arm, linked.seed, linked.noise, linked.repeat, linked.state) == ("b", 2, 1, 2, "submitted")
    assert linked.run_status == "admitted" and linked.ending is None
    counts = store.get_experiment(exp_id).counts
    assert (counts["planned"], counts["submitted"], counts["in_flight"]) == (15, 1, 1)
    assert "experiment_id" not in detail.model_dump()


def test_a_plain_run_has_no_experiment(store):
    assert store.get(admit(store)).experiment is None


@pytest.mark.parametrize(
    ("code", "case"),
    [
        ("slot_unknown", "unknown_slot"),
        ("slot_unknown", "unknown_experiment"),
        ("slot_taken", "taken"),
        ("slot_arm_mismatch", "variant"),
        ("slot_arm_mismatch", "base_for_variant_arm"),
        ("experiment_closed", "stopped"),
        ("experiment_closed", "finished"),
    ],
)
def test_refusals_keep_nothing(store, code, case):
    exp_id = create(store)
    slot, variant = key(exp_id), None
    if case == "unknown_slot":
        slot = key(exp_id, seed=99)
    elif case == "unknown_experiment":
        slot = key("missing")
    elif case == "taken":
        admit(store, slot)
    elif case == "variant":
        variant = "loose"
    elif case == "base_for_variant_arm":
        slot = key(exp_id, "b")
    else:
        store.set_experiment_status(exp_id, case)
    before_reserved, before_runs = reserved(store), len(store.list())
    with pytest.raises(AdmissionError) as err:
        admit(store, slot, variant=variant)
    assert err.value.code == code
    assert reserved(store) == before_reserved
    assert len(store.list()) == before_runs


def test_variant_arm_matches_its_variant(store):
    exp_id = create(store)
    run_id = admit(store, key(exp_id, "b"), variant="tight")
    assert store.get(run_id).experiment.arm == "b"


def test_api_submit_links_and_refuses(live_api):
    store = live_api.ledger
    exp_id = store.create_experiment(
        make_spec(),
        SPEC_YAML,
        arms={"a": {**ARMS["a"]}, "b": {**ARMS["a"]}},
        planned=plan_runs(make_spec()),
        git_rev=None,
        created_by="t",
    )
    body = {"agent_id": "research-analyst", "instruction": "Hi", "experiment": key(exp_id).model_dump()}

    def call(method, path, payload):
        status, _, raw = live_api.transport.request(method, path, json=payload)
        return status, json.loads(raw)

    status, out = call("POST", "/api/v1/runs/preview", body)
    assert status == 200 and store.experiment_slots(exp_id)[0].state == "planned"
    status, out = call("POST", "/api/v1/runs", body)
    assert status == 202
    status, detail = call("GET", f"/api/v1/runs/{out['run_id']}", None)
    assert detail["experiment"] == {"id": exp_id, "arm": "a", "seed": 1, "noise": 0, "repeat": 1, "attempt": 1}
    status, again = call("POST", "/api/v1/runs", body)
    assert status == 409 and again["detail"]["code"] == "slot_taken"
    status, _ = call("POST", "/api/v1/runs", {**body, "experiment": {**body["experiment"], "repeat": 0}})
    assert status == 422


def test_add_attempt_only_after_an_infrastructure_loss(store):
    exp_id = create(store)
    slot = key(exp_id)
    with pytest.raises(AdmissionError) as err:
        store.add_attempt(slot)  # still planned: no run at all
    assert err.value.code == "attempt_not_allowed"
    run_id = admit(store, slot)
    with pytest.raises(AdmissionError) as err:
        store.add_attempt(slot)  # live
    assert err.value.code == "attempt_not_allowed"
    store.settle(run_id, tokens_used=10, status="failed", terminal_reason="turns_exhausted")
    with pytest.raises(AdmissionError):
        store.add_attempt(slot)  # an agent outcome
    with pytest.raises(AdmissionError) as err:
        store.add_attempt(key(exp_id, seed=99))
    assert err.value.code == "slot_unknown"

    lost = key(exp_id, "b")
    lost_run = admit(store, lost, variant="tight")
    store.settle(lost_run, tokens_used=0, status="failed", terminal_reason="worker_lost")
    counts = store.get_experiment(exp_id).counts
    assert (counts["infrastructure_loss"], counts["failed"]) == (1, 1)
    assert store.add_attempt(lost) == 2
    with pytest.raises(AdmissionError):
        store.add_attempt(lost)  # attempt 2 has no run yet
    rows = [s for s in store.experiment_slots(exp_id) if s.arm == "b" and s.seed == 1 and s.noise == 0]
    assert [(s.attempt, s.state, s.ending) for s in rows if s.repeat == 1] == [
        (1, "submitted", "infrastructure"),
        (2, "planned", None),
    ]
    second = admit(store, lost, variant="tight")  # the new attempt takes a run
    assert store.get(second).experiment.attempt == 2
    counts = store.get_experiment(exp_id).counts
    assert counts["infrastructure_loss"] == 0 and counts["in_flight"] == 1


def test_add_attempt_refused_when_experiment_closed(store):
    exp_id = create(store)
    run_id = admit(store, key(exp_id))
    store.settle(run_id, tokens_used=0, status="failed", terminal_reason="worker_lost")
    store.set_experiment_status(exp_id, "stopped", "budget")
    with pytest.raises(AdmissionError) as err:
        store.add_attempt(key(exp_id))
    assert err.value.code == "experiment_closed"


def test_abandon_slot(store):
    exp_id = create(store)
    slot = key(exp_id)
    store.abandon_slot(slot)
    first = next(s for s in store.experiment_slots(exp_id) if (s.arm, s.seed, s.noise, s.repeat) == ("a", 1, 0, 1))
    assert first.state == "abandoned"
    assert store.get_experiment(exp_id).counts["abandoned"] == 1
    with pytest.raises(AdmissionError) as err:
        admit(store, slot)  # abandoned slots are not planned
    assert err.value.code == "slot_taken"

    live = key(exp_id, "a", seed=2)
    admit(store, live)
    with pytest.raises(AdmissionError) as err:
        store.abandon_slot(live)
    assert err.value.code == "slot_live"
    with pytest.raises(AdmissionError) as err:
        store.abandon_slot(key(exp_id, seed=99))
    assert err.value.code == "slot_unknown"


def test_status_validation_and_counts(store):
    exp_id = create(store)
    store.set_experiment_status(exp_id, "running")
    assert store.get_experiment(exp_id).status == "running"
    store.set_experiment_status(exp_id, "stopped", "ceiling reached")
    record = store.get_experiment(exp_id)
    assert (record.status, record.stop_reason) == ("stopped", "ceiling reached")
    with pytest.raises(ValueError):
        store.set_experiment_status(exp_id, "paused")
    with pytest.raises(Exception, match="missing"):
        store.set_experiment_status("missing", "running")

    exp_id = create(store)
    done = admit(store, key(exp_id, seed=1))
    failed = admit(store, key(exp_id, seed=2))
    cancelled = admit(store, key(exp_id, seed=1, repeat=2))
    admit(store, key(exp_id, seed=2, repeat=2))
    store.settle(done, tokens_used=5, status="succeeded", terminal_reason="completed")
    store.settle(failed, tokens_used=5, status="failed", terminal_reason="tokens_exhausted")
    store.settle(cancelled, tokens_used=0, status="cancelled", terminal_reason="cancelled_by_user")
    store.abandon_slot(key(exp_id, noise=1))
    c = store.get_experiment(exp_id).counts
    assert c == {
        "planned": 11,
        "submitted": 4,
        "abandoned": 1,
        "succeeded": 1,
        "failed": 1,
        "cancelled": 1,
        "infrastructure_loss": 0,
        "in_flight": 1,
    }


def test_an_existing_database_gains_the_tables(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(MIGRATIONS[:10], start=1):
        for statement in _split(script):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version={n}")
    conn.execute(
        "INSERT INTO budget_accounts (id, limit_tokens) VALUES ('default', 1000000)",
    )
    conn.close()
    ledger = Ledger(path)
    run_id = admit(ledger)  # admitted with the new schema, no slot
    assert ledger.get(run_id).experiment is None
    exp_id = create(ledger)
    assert ledger.get_experiment(exp_id) is not None
    with sqlite3.connect(path) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 15
        cols = {r[1] for r in check.execute("PRAGMA table_info(runs)")}
    assert {"experiment_id", "experiment_arm", "experiment_seed", "experiment_attempt"} <= cols
