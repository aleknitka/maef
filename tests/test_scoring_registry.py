# ruff: noqa: F811  (the `fake` fixture is imported from test_experiment_cli)
"""The metric registry (phase 4.1): registration, the built-in metrics, storage, rescoring, the routes, the report."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from maef_api import main
from maef_api._sql_postgres import MIGRATIONS as PG_MIGRATIONS
from maef_api.cli import main as cli_main
from maef_api.client import MaefClientError
from maef_api.ledger import MIGRATIONS, Ledger, UnknownRun, _split
from maef_api.lint import lint_experiments
from maef_api.models import RunRecord
from maef_api.scoring import REGISTRY, MetricDef, RunData, all_versions, latest, list_metrics, metric, score_run
from maef_api.scoring import service as scoring_service
from maef_api.scoring.registry import GROUPS, RegistryError
from test_experiment_cli import GOOD_GRADE, fake, http, token_for, write_spec  # noqa: F401  (fake is a fixture)
from test_experiment_spec import BASE
from test_experiment_store import admit

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def record(status="succeeded", seconds: float | None = 30.0, **over) -> RunRecord:
    data = {
        "id": "r1",
        "status": status,
        "agent_id": "a",
        "git_rev": None,
        "dirty": False,
        "definition_digest": "d",
        "profile_digest": "p",
        "effective_budget": {"max_tokens": 1000, "max_turns": 3},
        "reserved_tokens": 1000,
        "tokens_used": 10,
        "terminal_reason": "completed",
        "created_at": T0.isoformat(),
        "finished_at": None if seconds is None else (T0 + timedelta(seconds=seconds)).isoformat(),
    }
    return RunRecord.model_validate(data | over)


def usage(i=100, o=10, cost=None, **extra):
    payload = {"input_tokens": i, "output_tokens": o, **extra}
    if cost is not None:
        payload["cost_usd"] = cost
    return {"seq": 1, "type": "usage.recorded", "ts": "t", "payload": payload}


def data(events=(), grades=None, price=None, transcript=None, **kw) -> RunData:
    loader = (lambda: transcript) if transcript is not None else None
    return RunData(record(**kw), list(events), grades or {}, price, loader)


def values(run_data: RunData) -> dict[str, float | None]:
    return {r.metric: r.value for r in score_run(run_data)}


# --- the registry ---


def test_registry_lists_the_latest_of_each_metric_sorted_by_group_then_name():
    listed = list_metrics()
    assert [(m.group, m.name) for m in listed] == sorted(
        ((m.group, m.name) for m in listed), key=lambda gn: (GROUPS.index(gn[0]), gn[1])
    )
    assert {m.name for m in listed} >= {
        "success",
        "hidden_pass_rate",
        "test_first",
        "tokens_total",
        "cost_usd",
        "turns",
        "duration_seconds",
    }
    by_name = {m.name: m for m in listed}
    assert (by_name["success"].group, by_name["success"].unit, by_name["success"].higher_is_better) == (
        "outcome",
        "1/0",
        True,
    )
    assert (by_name["tokens_total"].group, by_name["tokens_total"].higher_is_better) == ("efficiency", False)
    assert all(m.description for m in listed)
    assert (by_name["success"].version, by_name["hidden_pass_rate"].version) == (2, 2)  # v1 kept, see test_metrics_*
    assert [m.version for m in all_versions("success")] == [1, 2]
    assert latest("turns") is by_name["turns"] and [m.version for m in all_versions("turns")] == [1]
    assert latest("no_such_metric") is None


def test_registry_refuses_a_duplicate_name_and_version_and_bad_names():
    local: dict = {}

    @metric("demo", 1, "outcome", "x", None, "d", registry=local)
    def demo(_):
        return 1.0

    assert demo(None) == 1.0 and ("demo", 1) in local
    with pytest.raises(RegistryError, match="already registered"):
        metric("demo", 1, "outcome", "x", None, "d", registry=local)(lambda _: 2.0)
    metric("demo", 2, "outcome", "x", None, "d", registry=local)(lambda _: 2.0)  # a new version is fine
    for bad in ("Demo", "1x", "a-b", "", "x" * 64):
        with pytest.raises(RegistryError):
            metric(bad, 1, "outcome", "x", None, "d", registry=local)(lambda _: 1.0)
    with pytest.raises(RegistryError):
        metric("fine", 0, "outcome", "x", None, "d", registry=local)(lambda _: 1.0)
    assert ("demo", 1) not in REGISTRY and ("fine", 1) not in REGISTRY


# --- the built-in metrics ---


def test_registry_builtins_count_tokens_turns_duration_and_success():
    v = values(data([usage(100, 10), usage(50, 5, cache_read_tokens=20), {"type": "tool.result", "payload": {}}]))
    assert (v["tokens_total"], v["turns"], v["duration_seconds"], v["success"]) == (165.0, 2.0, 30.0, 1.0)
    failed = values(data([], status="failed", seconds=None))
    assert (failed["success"], failed["turns"], failed["tokens_total"], failed["duration_seconds"]) == (
        0.0,
        0.0,
        0.0,
        None,
    )


def test_registry_cost_is_reported_else_priced_else_none():
    reported = values(data([usage(cost=0.5), usage(cost=0.25)], price=lambda t: 99.0))
    assert reported["cost_usd"] == 0.75  # the provider's figure wins over a price
    seen = []

    def price(tokens):
        seen.append(tokens)
        return 1.5

    priced = values(data([usage(100, 10, cache_read_tokens=40, cache_write_tokens=5), usage(1, 2)], price=price))
    assert priced["cost_usd"] == 1.5
    assert seen == [{"input": 101, "output": 12, "cache_read": 40, "cache_write": 5}]
    assert values(data([usage()]))["cost_usd"] is None  # no report, no price


def test_registry_hidden_pass_rate_needs_a_grade_with_cases():
    assert values(data())["hidden_pass_rate"] is None
    assert values(data(grades={"bench": {"passed": 3, "failed": 1}}))["hidden_pass_rate"] == 0.75
    assert values(data(grades={"bench": {"passed": 0, "failed": 0}}))["hidden_pass_rate"] is None
    assert values(data(grades={"bench": {"passed": 1, "failed": 1, "error": "boom"}}))["hidden_pass_rate"] is None
    assert values(data(grades={"other": {"passed": 1, "failed": 0}}))["hidden_pass_rate"] is None


def _step(turn, argv, result=None):
    """One assistant turn with a run_command call, then its tool result (the shape `bench.trace` reads)."""
    args = {"argv": argv, "stdin": None}
    rows = [{"type": "assistant", "turn": turn, "tool_calls": [{"id": f"c{turn}", "name": "run_command"}]}]
    if result is not None:
        rows.append(
            {"type": "tool", "turn": turn, "name": "run_command", "arguments": args, "content": json.dumps(result)}
        )
    else:
        rows.append({"type": "tool", "turn": turn, "name": "run_command", "arguments": args, "content": "{}"})
    return rows


def _transcript(*steps) -> str:
    return "\n".join(json.dumps(row) for step in steps for row in step)


RED = {"exit_code": 1, "stdout": "", "stderr": "Ran 1 test\n\nFAILED (failures=1)", "timed_out": False}
GREEN = {"exit_code": 0, "stdout": "", "stderr": "Ran 1 test\n\nOK", "timed_out": False}


def test_registry_tdd_verdict_ok_is_one_only_for_red_to_green():
    assert values(data())["test_first"] is None  # no transcript stored
    write_test = ["sh", "-c", "echo x > /workspace/test_a.py"]
    write_impl = ["sh", "-c", "echo x > /workspace/a.py"]
    run = ["python3", "-m", "unittest"]
    red_green = _transcript(_step(1, write_test), _step(2, run, RED), _step(3, write_impl), _step(4, run, GREEN))
    assert values(data(transcript=red_green))["test_first"] == 1.0
    never_red = _transcript(_step(1, write_test), _step(2, write_impl), _step(3, run, GREEN))
    assert values(data(transcript=never_red))["test_first"] == 0.0
    code_first = _transcript(_step(1, write_impl), _step(2, write_test))
    assert values(data(transcript=code_first))["test_first"] == 0.0
    assert values(data(transcript="not json at all"))["test_first"] is None  # rows that do not parse: none


def test_registry_the_transcript_is_loaded_lazily_and_once():
    calls = []
    d = RunData(record(), [], {}, None, lambda: calls.append(1) or "")
    values_without_transcript = {r.metric: r.value for r in score_run(d, [latest("turns"), latest("success")])}
    assert calls == [] and values_without_transcript["turns"] == 0.0
    score_run(d, [latest("test_first")])
    score_run(d, [latest("test_first")])
    assert calls == [1]


def test_registry_a_failing_metric_is_isolated_and_none_means_not_applicable():
    local: dict = {}
    metric("boom", 1, "safety", "x", None, "d", registry=local)(lambda _: 1 / 0)
    metric("long", 1, "safety", "x", None, "d", registry=local)(lambda _: (_ for _ in ()).throw(ValueError("x" * 900)))
    metric("na", 1, "safety", "x", None, "d", registry=local)(lambda _: None)
    metric("nan", 1, "safety", "x", None, "d", registry=local)(lambda _: float("nan"))
    metric("fine", 1, "safety", "x", None, "d", registry=local)(lambda _: True)
    rows = {r.metric: r for r in score_run(data(), list(local.values()))}
    assert (rows["boom"].value, rows["boom"].error) == (None, "ZeroDivisionError: division by zero")
    assert (
        rows["long"].value is None and len(rows["long"].error) == 500 and rows["long"].error.startswith("ValueError: x")
    )
    assert (rows["na"].value, rows["na"].error) == (None, None)
    assert rows["nan"].value is None and "not a finite number" in rows["nan"].error
    assert (rows["fine"].value, rows["fine"].error) == (1.0, None)
    assert all(r.version == 1 for r in rows.values())


# --- storage ---


@pytest.fixture
def store(ledger_target):
    s = Ledger(ledger_target("scoring.db"))
    s.ensure_account("default", 10_000_000)
    return s


def settled(store, status="succeeded"):
    run_id = admit(store)
    store.append(run_id, "usage.recorded", {"input_tokens": 100, "output_tokens": 10, "turn": 1})
    store.settle(run_id, tokens_used=110, status=status, terminal_reason="completed")
    return run_id


def test_registry_scores_upsert_once_per_run_metric_and_version(store):
    run_id = settled(store)
    first = scoring_service.score_and_store(store, None, run_id)
    again = scoring_service.score_and_store(store, None, run_id)
    stored = store.run_scores(run_id)
    assert len(stored) == len(first) == len(again) == len(list_metrics())
    assert {(r["metric"], r["version"]) for r in stored} == {(m.name, m.version) for m in list_metrics()}
    by = {r["metric"]: r for r in stored}
    assert (by["tokens_total"]["value"], by["turns"]["value"], by["success"]["value"]) == (110.0, 1.0, 1.0)
    assert by["hidden_pass_rate"]["value"] is None and by["hidden_pass_rate"]["error"] is None
    assert by["cost_usd"]["value"] is None
    with pytest.raises(UnknownRun):
        scoring_service.score_and_store(store, None, "missing")
    with pytest.raises(scoring_service.ScoringError) as err:
        scoring_service.score_and_store(store, None, run_id, ["nope"])
    assert err.value.code == "unknown_metric"


def test_registry_grades_replace_per_grader_and_feed_the_metric(store):
    run_id = settled(store)
    store.record_grade(run_id, "bench", {"passed": 1, "failed": 3})
    store.record_grade(run_id, "bench", {"passed": 3, "failed": 1})
    store.record_grade(run_id, "other", {"x": 1})
    assert store.run_grades(run_id) == {"bench": {"passed": 3, "failed": 1}, "other": {"x": 1}}
    scoring_service.score_and_store(store, None, run_id, ["hidden_pass_rate"])
    assert [r["value"] for r in store.run_scores(run_id)] == [0.75]
    with pytest.raises(UnknownRun):
        store.record_grade("missing", "bench", {})


def test_registry_a_version_bump_writes_v2_rows_and_keeps_v1(store, monkeypatch):
    run_id = settled(store)
    scoring_service.score_and_store(store, None, run_id, ["turns"])
    monkeypatch.setitem(
        REGISTRY, ("turns", 2), MetricDef("turns", 2, "efficiency", "count", False, "turns, redefined", lambda d: 42.0)
    )
    assert latest("turns").version == 2 and [m.version for m in all_versions("turns")] == [1, 2]
    scoring_service.score_and_store(store, None, run_id, ["turns"])
    rows = store.run_scores(run_id)
    assert [(r["metric"], r["version"], r["value"]) for r in rows] == [("turns", 1, 1.0), ("turns", 2, 42.0)]
    assert [(r["version"], r["value"]) for r in store.run_scores(run_id, latest_only=True)] == [(2, 42.0)]
    assert store.scores_for_runs([run_id, "other"], ["turns", "success"]) == {
        (run_id, "turns"): {"version": 2, "value": 42.0, "error": None, "note": None}
    }
    assert store.scores_for_runs([], ["turns"]) == {}


def test_registry_tables_exist_on_both_backends_and_a_v12_sqlite_database_opens(store, tmp_path):
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM run_scores").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM run_grades").fetchone()["n"] == 0
    assert len(MIGRATIONS) == 20 and len(PG_MIGRATIONS) == 13
    path = tmp_path / "v12.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(MIGRATIONS[:12], start=1):
        for statement in _split(script):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version={n}")
    conn.close()
    old = Ledger(path)
    with sqlite3.connect(path) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert {r[1] for r in check.execute("PRAGMA table_info(run_scores)")} == {
            "run_id",
            "metric",
            "version",
            "value",
            "error",
            "note",
            "scored_at",
        }
    old.ensure_account("default", 1_000_000)
    assert old.run_scores(settled(old)) == []


# --- the routes ---


def submit_and_drain(fake_env):
    run_id = fake_env.client.submit("tdd-engineer", "task")["run_id"]
    fake_env.drain()
    return run_id


def flush():
    main._scoring_pool.submit(lambda: None).result(timeout=10)


def test_registry_a_settled_run_is_scored_automatically(fake):
    fake.api.ledger.on_terminal = main._score_terminal  # what the API process installs on its own ledger
    run_id = submit_and_drain(fake)
    flush()
    rows = {r["metric"]: r for r in fake.api.ledger.run_scores(run_id)}
    assert set(rows) == {m.name for m in list_metrics()}
    assert rows["success"]["value"] == 1.0 and rows["turns"]["value"] == 1.0 and rows["tokens_total"]["value"] == 110.0


def test_registry_the_settle_survives_a_failing_hook(fake, caplog):
    def broken(_run_id):
        raise RuntimeError("scoring is down")

    fake.api.ledger.on_terminal = broken
    run_id = submit_and_drain(fake)
    assert fake.api.ledger.status(run_id) == "succeeded"
    assert "terminal hook failed" in caplog.text


def test_registry_the_scores_route_scores_lazily_and_lists_versions(fake, monkeypatch):
    run_id = submit_and_drain(fake)  # no hook installed: nothing stored yet
    assert fake.api.ledger.run_scores(run_id) == []
    rows = fake.client.run_scores(run_id)
    assert {r["metric"] for r in rows} == {m.name for m in list_metrics()}
    assert set(rows[0]) == {"metric", "version", "value", "error", "note", "scored_at"}
    monkeypatch.setitem(
        REGISTRY, ("turns", 2), MetricDef("turns", 2, "efficiency", "count", False, "redefined", lambda d: 7.0)
    )
    latest_rows = {r["metric"]: r for r in fake.client.run_scores(run_id)}
    assert (latest_rows["turns"]["version"], latest_rows["turns"]["value"]) == (2, 7.0)  # filled in lazily
    every = [(r["metric"], r["version"]) for r in fake.client.run_scores(run_id, all_versions=True)]
    assert ("turns", 1) in every and ("turns", 2) in every
    with pytest.raises(MaefClientError) as err:
        fake.client.run_scores("nope")
    assert err.value.status == 404 and err.value.code == "run_not_found"


def test_registry_posting_a_grade_stores_it_and_rescores_the_run(fake):
    run_id = submit_and_drain(fake)
    rows = fake.client.run_grade(run_id, "bench", {"passed": 3, "failed": 1, "errors": []})
    by = {r["metric"]: r for r in rows}
    assert by["hidden_pass_rate"]["value"] == 0.75
    assert fake.api.ledger.run_grades(run_id)["bench"]["passed"] == 3
    again = {r["metric"]: r for r in fake.client.run_grade(run_id, "bench", {"passed": 1, "failed": 1})}
    assert again["hidden_pass_rate"]["value"] == 0.5
    assert len([r for r in fake.api.ledger.run_scores(run_id) if r["metric"] == "hidden_pass_rate"]) == 1
    api = http(fake.api)
    assert api.post(f"/api/v1/runs/{run_id}/grades", json={"grader": "Bad Name", "result": {}}).status_code == 422
    missing = api.post("/api/v1/runs/nope/grades", json={"grader": "bench", "result": {}})
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "run_not_found"
    assert (
        api.post(f"/api/v1/runs/{run_id}/grades", json={"grader": "bench", "result": {"x": "y" * 70000}}).status_code
        == 422
    )


def test_registry_rescore_by_run_and_by_experiment_with_scope_checks(fake):
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    run_id = fake.client.submit("tdd-engineer", "task", experiment=slot)["run_id"]
    fake.drain()
    result = fake.client.rescore(run_id=run_id, metrics=["turns", "success"])
    assert result == {"runs": 1, "rows_written": 2, "errors": []}
    everything = fake.client.rescore(experiment_id=exp_id)
    assert everything["runs"] == 1 and everything["rows_written"] == len(list_metrics()) and everything["errors"] == []
    api = http(fake.api)
    for body in ({}, {"run_id": run_id, "experiment_id": exp_id}):
        assert api.post("/api/v1/scoring/rescore", json=body).status_code == 422
    assert api.post("/api/v1/scoring/rescore", json={"run_id": "nope"}).status_code == 404
    assert api.post("/api/v1/scoring/rescore", json={"experiment_id": "nope"}).status_code == 404
    assert api.post("/api/v1/scoring/rescore", json={"run_id": run_id, "metrics": ["nope"]}).status_code == 422
    for scope in ("read", "runs:write"):
        denied = http(fake.api, token_for(fake.api, scope))
        assert denied.post("/api/v1/scoring/rescore", json={"run_id": run_id}).status_code == 403
    allowed = http(fake.api, token_for(fake.api, "experiments:write"))
    assert allowed.post("/api/v1/scoring/rescore", json={"run_id": run_id}).status_code == 200
    assert http(fake.api, token_for(fake.api, "read")).get(f"/api/v1/runs/{run_id}/scores").status_code == 200
    assert (
        http(fake.api, token_for(fake.api, "read"))
        .post(f"/api/v1/runs/{run_id}/grades", json={"grader": "bench", "result": {}})
        .status_code
        == 403
    )


def test_registry_rescore_never_runs_a_sandbox_or_a_model(fake, monkeypatch):
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    run_id = fake.client.submit("tdd-engineer", "task", experiment=slot)["run_id"]
    fake.drain()
    calls_before, runs_before = len(fake.api.adapter.calls), len(fake.api.ledger.list())

    def forbidden(*_a, **_k):
        raise AssertionError("rescoring must not start a worker, a sandbox or a model call")

    monkeypatch.setattr(type(fake.api.worker), "run_once", forbidden)
    monkeypatch.setattr(type(fake.api.adapter), "converse", forbidden)
    monkeypatch.setattr(main.runs, "submit", forbidden)
    monkeypatch.setattr("maef_api.sandbox.Sandbox", forbidden, raising=False)
    fake.client.rescore(run_id=run_id)
    fake.client.rescore(experiment_id=exp_id)
    assert (len(fake.api.adapter.calls), len(fake.api.ledger.list())) == (calls_before, runs_before)


def test_registry_rescore_reports_a_metric_that_errors(fake, monkeypatch):
    run_id = submit_and_drain(fake)

    def boom(_):
        raise ValueError("bad")

    monkeypatch.setitem(REGISTRY, ("turns", 2), MetricDef("turns", 2, "efficiency", "count", False, "b", boom))
    result = fake.client.rescore(run_id=run_id, metrics=["turns"])
    assert result["errors"] == [{"run_id": run_id, "metric": "turns", "version": 2, "error": "ValueError: bad"}]
    assert cli_main(["metrics", "rescore", "--run", run_id, "--metric", "turns"], client=fake.client) == 1


# --- the report ---


def test_registry_the_report_shows_registry_versions_and_the_numbers_it_always_had(fake):
    code, _out, err = fake.run()
    assert code == 0, err
    exp_id = fake.only_experiment()
    report = fake.client.experiment_report(exp_id)
    assert report["metric_versions"] == {"hidden_pass_rate": 2, "tokens_total": 1, "turns": 1, "success_rate": 2}
    arm = report["arms"]["with-skill"]
    assert arm["hidden_pass_rate"]["n_obs"] == 4 and arm["hidden_pass_rate"]["mean"] == pytest.approx(0.75)
    assert arm["turns"]["mean"] == 1.0 and arm["success_rate"]["mean"] == 1.0
    assert arm["tokens_total"]["mean"] == 110.0
    # the stored rows are what the report read: one grade per run, one row per metric
    rows = fake.api.ledger.scores_for_runs(fake.api.ledger.run_ids_of_experiment(exp_id), ["hidden_pass_rate"])
    assert {v["version"] for v in rows.values()} == {2} and {v["value"] for v in rows.values()} == {0.75}
    assert GOOD_GRADE["passed"] == 3
    assert cli_main(["experiment", "report", exp_id], client=fake.client) == 0


def test_registry_the_report_text_labels_each_metric_with_its_version(fake, capsys):
    code, _out, err = fake.run()
    assert code == 0, err
    exp_id = fake.only_experiment()
    capsys.readouterr()
    assert cli_main(["experiment", "report", exp_id], client=fake.client) == 0
    text = capsys.readouterr().out
    assert "hidden_pass_rate@2" in text and "tokens_total@1" in text and "success_rate@2" in text


def test_registry_an_external_metric_still_reads_posted_scores(fake):
    write_spec(fake.root, metrics=["tokens_total", "style"])
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    run_id = fake.client.submit("tdd-engineer", "task", experiment=slot)["run_id"]
    fake.drain()
    fake.client.experiment_scores(exp_id, run_id, {"style": 4}, "judge")
    fake.client.submit("tdd-engineer@no-python-skill", "task", experiment={**slot, "arm": "without-skill"})
    other = fake.api.ledger.run_ids_of_experiment(exp_id)[-1]
    fake.drain()
    fake.client.experiment_scores(exp_id, other, {"style": 3}, "judge")
    report = fake.client.experiment_report(exp_id)
    assert report["metric_versions"] == {"tokens_total": 1, "style": None}
    assert (
        report["arms"]["with-skill"]["style"]["mean"] == 4.0 and report["arms"]["without-skill"]["style"]["mean"] == 3.0
    )


def test_registry_external_scores_under_a_registry_name_are_refused_whole(fake):
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    run_id = fake.client.submit("tdd-engineer", "task", experiment=slot)["run_id"]
    fake.drain()
    for name in ("hidden_pass_rate", "success_rate"):
        with pytest.raises(MaefClientError) as err:
            fake.client.experiment_scores(exp_id, run_id, {"style": 1, name: 0.5}, "t")
        assert (err.value.status, err.value.code) == (422, "registry_metric")
        assert f"{name} is a registry metric; post a grade (POST /runs/{{id}}/grades) instead" in str(err.value)
    assert fake.api.ledger.experiment_scores(exp_id) == []  # not even `style`
    assert fake.client.experiment_scores(exp_id, run_id, {"style": 1}, "t")["recorded"] == ["style"]


def test_registry_the_report_renders_when_scoring_fails(fake, monkeypatch):
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    fake.client.submit("tdd-engineer", "task", experiment=slot)
    fake.drain()

    def broken(*_a, **_k):
        raise RuntimeError("scoring is down")

    monkeypatch.setattr(scoring_service, "ensure_scored", broken)
    report = fake.client.experiment_report(exp_id)
    assert report["arms"]["with-skill"]["tokens_total"]["mean"] is None  # nothing stored, but the report renders


# --- lint and the CLI ---


def test_registry_lint_warns_about_a_metric_outside_the_registry(tmp_path):
    from test_experiment_spec import make_project

    root = make_project(tmp_path)
    (root / "experiments").mkdir()
    spec = {**BASE, "metrics": ["hidden_pass_rate", "success_rate", "style"]}
    (root / "experiments" / "x.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))
    findings = [f for f in lint_experiments(root) if f.path == "experiments/x.yaml"]
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "metric style is not in the registry; it must be posted as an external score")
    ]


def test_registry_cli_lists_metrics_as_a_table_and_as_json(capsys):
    assert cli_main(["metrics", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [m["name"] for m in listed] == [m.name for m in list_metrics()]
    assert set(listed[0]) == {"name", "version", "group", "unit", "higher_is_better", "description"}
    assert cli_main(["metrics", "list"]) == 0
    text = capsys.readouterr().out
    assert "hidden_pass_rate" in text and "efficiency" in text and "lower" in text


def test_registry_cli_rescore_prints_a_summary(fake, capsys):
    run_id = submit_and_drain(fake)
    capsys.readouterr()
    assert cli_main(["metrics", "rescore", "--run", run_id], client=fake.client) == 0
    assert f"rescored 1 run(s): {len(list_metrics())} score row(s) written, 0 error(s)" in capsys.readouterr().out
    assert cli_main(["metrics", "rescore"], client=fake.client) == 2  # a target is required
