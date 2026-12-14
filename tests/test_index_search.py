"""Index search (maef#453): `maef experiment list` / `maef runs search` filters, on both ledgers, and the API/CLI."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from maef_api.cli import main as cli_main
from maef_api.experiments import plan_runs
from maef_api.ledger import Ledger
from maef_api.models import Budget
from maef_api.search import Filters
from test_experiment_cli import fake  # noqa: F401  (fake is a fixture)
from test_experiment_store import ARMS, SPEC_YAML, admit, create, key, make_spec
from test_ledger import definition

TODAY = datetime.now(UTC).date()


def other_model(profile_id):
    pinned = definition()
    return pinned.model_copy(
        update={
            "agent": pinned.agent.model_copy(update={"id": "other-agent"}),
            "profile": pinned.profile.model_copy(update={"id": profile_id}),
        }
    )


def populate(store: Ledger) -> dict:
    """Two experiments (arith: research-analyst vs @tight, accuracy; shapes: other-agent, latency) and a plain run."""
    store.ensure_account("default", 100_000_000)
    e1 = create(store, model_profiles=["test-model"])
    spec2 = make_spec(
        id="shapes-ab",
        arms={"a": {"agent": "other-agent"}, "b": {"agent": "other-agent@wide"}},
        task={"family": "shapes", "noise_levels": [0], "seeds": [1]},
        metrics=["latency"],
        splits={"dev": [1]},
        repeats=1,
    )
    arms2 = {
        "a": {**ARMS["a"], "agent": "other-agent"},
        "b": {**ARMS["b"], "agent": "other-agent@wide"},
    }
    e2 = store.create_experiment(
        spec2,
        SPEC_YAML,
        arms=arms2,
        planned=plan_runs(spec2),
        git_rev=None,
        created_by="t",
        model_profiles=["alt-model"],
    )
    done = admit(store, key(e1, "a"))
    store.settle(done, tokens_used=5, status="succeeded", terminal_reason="completed")
    lost = admit(store, key(e1, "b", seed=1), variant="tight")
    store.settle(lost, tokens_used=0, status="failed", terminal_reason="worker_lost")
    bad = admit(store, key(e1, "b", seed=2), variant="tight")
    store.settle(bad, tokens_used=0, status="failed", terminal_reason="setup_error:RuntimeError")
    alt = store.admit(
        other_model("alt-model"),
        Budget(max_tokens=400_000, max_turns=1),
        prompt_bytes=105,
        instruction="Q?",
        slot=key(e2, "a", seed=1, noise=0, repeat=1),
    )
    plain = admit(store)
    store.record_scores(e1, done, {"accuracy": 0.9}, "test")
    with store._transaction() as conn:
        conn.execute(
            "UPDATE runs SET served_values=? WHERE id=?",
            (json.dumps([{"model_id": "gpt-served-1", "provider": "p", "count": 1}], sort_keys=True), plain),
        )
    return {"e1": e1, "e2": e2, "done": done, "lost": lost, "bad": bad, "alt": alt, "plain": plain}


@pytest.fixture
def pop(ledger_target):
    store = Ledger(ledger_target("index.db"))
    return store, populate(store)


def ids(records) -> set[str]:
    return {r.id for r in records}


def test_index_search_experiments_filters(pop):
    store, p = pop
    find = lambda **kw: ids(store.list_experiments(Filters(**kw)))  # noqa: E731
    assert find() == {p["e1"], p["e2"]}
    assert find(agent="research-analyst") == {p["e1"]}  # the base id matches arms with a variant too
    assert find(agent="research-analyst@tight") == {p["e1"]}
    assert find(agent="research-analyst@wide") == set()
    assert find(agent="other-agent") == {p["e2"]}
    assert find(model="test-model") == {p["e1"]}
    assert find(model="alt-model") == {p["e2"]}
    assert find(model="gpt-served-1") == set()  # served by a run outside any experiment
    assert find(family="arith") == {p["e1"]} and find(family="shapes") == {p["e2"]}
    assert find(metric="accuracy") == {p["e1"]} and find(metric="latency") == {p["e2"]}
    assert find(family="arith", metric="latency") == set()
    assert find(since=TODAY, until=TODAY) == {p["e1"], p["e2"]}
    assert find(since=TODAY + timedelta(days=1)) == set()
    assert find(until=TODAY - timedelta(days=1)) == set()
    assert find(agent="nobody") == set()


def test_index_search_experiment_pages_are_stable_and_newest_first(pop):
    store, p = pop
    everything = [r.id for r in store.list_experiments()]
    assert everything == [p["e2"], p["e1"]]
    assert [r.id for r in store.list_experiments(limit=1)] == [p["e2"]]
    assert [r.id for r in store.list_experiments(limit=1, offset=1)] == [p["e1"]]
    assert store.list_experiments(limit=1, offset=2) == []
    assert [r.id for r in store.list_experiments(offset=1)] == [p["e1"]]
    page = store.list_experiments(Filters(agent="research-analyst"), limit=5)
    assert page[0].counts["submitted"] == 3  # slot counts come only from the page's experiments


def test_index_search_runs_filters(pop):
    store, p = pop
    find = lambda **kw: ids(store.list(Filters(**kw)))  # noqa: E731
    allruns = {p["done"], p["lost"], p["bad"], p["alt"], p["plain"]}
    assert find() == allruns
    assert find(agent="research-analyst") == {p["done"], p["lost"], p["bad"], p["plain"]}
    assert find(agent="research-analyst@tight") == {p["lost"], p["bad"]}
    assert find(model="alt-model") == {p["alt"]}
    assert find(model="test-model") == allruns - {p["alt"]}
    assert find(model="gpt-served-1") == {p["plain"]}  # a served model id
    assert find(family="arith") == {p["done"], p["lost"], p["bad"]}
    assert find(family="shapes") == {p["alt"]}
    assert find(metric="accuracy") == {p["done"]} and find(metric="latency") == set()
    assert find(arm="b") == {p["lost"], p["bad"]} and find(arm="a") == {p["done"], p["alt"]}
    assert find(experiment=p["e1"]) == {p["done"], p["lost"], p["bad"]}
    assert find(ending="agent") == {p["done"]}
    assert find(ending="infrastructure") == {p["lost"]}
    assert find(ending="configuration") == {p["bad"]}
    assert find(ending="worker_lost") == {p["lost"]} and find(ending="setup_error") == {p["bad"]}
    assert find(ending="setup_error:RuntimeError") == {p["bad"]} and find(ending="setup_err") == set()
    assert find(since=TODAY) == allruns and find(since=TODAY + timedelta(days=1)) == set()
    assert find(until=TODAY - timedelta(days=1)) == set()
    assert find(agent="research-analyst", arm="b", ending="infrastructure") == {p["lost"]}
    assert find(agent="x'; DROP TABLE runs; --") == set() and ids(store.list()) == allruns  # a value is never SQL


def test_index_search_run_pages(pop):
    store, _ = pop
    newest_first = [r.id for r in store.list()]
    assert [r.id for r in store.list(limit=2)] == newest_first[:2]
    assert [r.id for r in store.list(limit=2, offset=2)] == newest_first[2:4]
    assert [r.id for r in store.list(offset=4)] == newest_first[4:]


def test_index_search_counts_and_no_headline_without_a_report(pop):
    store, p = pop
    assert store.experiment_run_counts([p["e1"], p["e2"], "nope"]) == {p["e1"]: 3, p["e2"]: 1}
    assert store.experiment_run_counts([]) == {}


def test_index_search_old_experiments_are_backfilled(ledger_target):
    store = Ledger(ledger_target("old.db"))
    store.ensure_account("default", 10_000_000)
    exp = create(store)
    with store._transaction() as conn:  # an experiment as it was stored before the index existed
        conn.execute("DELETE FROM experiment_index WHERE experiment_id=?", (exp,))
        conn.execute(
            "UPDATE experiments SET family=NULL, spec_yaml=? WHERE id=?",
            ("id: a\ntask: {family: arith}\nmetrics: [accuracy]\n", exp),
        )
    admit(store, key(exp, "a"))
    store._backfill_experiment_index()
    assert ids(store.list_experiments(Filters(family="arith", metric="accuracy", model="test-model"))) == {exp}
    assert ids(store.list_experiments(Filters(agent="research-analyst@tight"))) == {exp}


def test_index_search_api_and_cli(fake):  # noqa: F811
    p = populate(fake.api.ledger)
    client = fake.client
    items = client.experiment_list(agent="research-analyst", metric="accuracy")
    assert [i["id"] for i in items] == [p["e1"]]
    assert (items[0]["arm_count"], items[0]["run_count"], items[0]["status"], items[0]["headline"]) == (
        2,
        3,
        "planned",
        None,
    )
    assert client.experiment_list(limit=1, offset=1)[0]["id"] == p["e1"]
    assert client.experiment_list(family="none") == []
    assert {r["id"] for r in client.list_runs(ending="infrastructure")} == {p["lost"]}
    assert len(client.list_runs(limit=2)) == 2

    assert cli_main(["runs", "search", "--ending", "configuration", "--json"], client=client) == 0
    assert cli_main(["runs", "search", "--agent", "nobody"], client=client) == 0
    assert cli_main(["experiment", "list", "--family", "arith", "--since", TODAY.isoformat()], client=client) == 0
    assert cli_main(["runs", "search", "--since", "yesterday"], client=client) == 2  # not a date: usage error


def test_index_search_cli_output(fake, capsys):  # noqa: F811
    p = populate(fake.api.ledger)
    capsys.readouterr()
    assert cli_main(["runs", "search", "--ending", "configuration", "--json"], client=fake.client) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["id"] == p["bad"] and row["ending"] == "configuration"
    assert cli_main(["runs", "search", "--agent", "nobody", "--json"], client=fake.client) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert cli_main(["experiment", "list", "--family", "arith"], client=fake.client) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith(p["e1"]) and "arms=2" in line and "runs=3" in line


def test_index_search_headline_comes_from_the_stored_report_only(pop):
    from maef_api.artifacts import InMemoryArtifactStore
    from maef_api.experiments import service

    store, p = pop
    blobs = InMemoryArtifactStore()
    assert service.search(store, blobs, Filters())[1].headline is None  # no report: blank, nothing computed
    report = {
        "comparisons": [
            {"metric": "cost", "arm": "b", "baseline": "a", "diff": {"mean": 0.5}, "verdict": "inconclusive"},
            {"metric": "accuracy", "arm": "b", "baseline": "a", "diff": {"mean": 0.25}, "verdict": "better"},
        ]
    }
    ref = blobs.put(json.dumps(report).encode(), name="r.json", mime="application/json")
    store.record_experiment_report(p["e1"], ref.digest, "json", {}, "c")
    by_id = {i.id: i for i in service.search(store, blobs, Filters(metric="accuracy"))}
    assert by_id[p["e1"]].headline == {
        "metric": "accuracy",
        "arm": "b",
        "baseline": "a",
        "diff": 0.25,
        "verdict": "better",
    }
    assert service.search(store, blobs, Filters())[1].headline["metric"] == "cost"  # no metric filter: the first
    assert service.search(store, None, Filters())[1].headline is None
