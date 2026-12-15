"""The statistical experiment report (phase 4.4): building it from stored data, rendering, storing, the routes."""

# ruff: noqa: F811  (the `fake` fixture is imported from test_experiment_cli)
import json
import os
import sqlite3
from pathlib import Path

import jsonschema
import pytest
import yaml

from maef_api import main
from maef_api._sql_postgres import MIGRATIONS as PG_MIGRATIONS
from maef_api.artifacts import InMemoryArtifactStore
from maef_api.cli import main as cli_main
from maef_api.experiments import ExperimentSpec, plan_runs
from maef_api.experiments import report as rep
from maef_api.experiments.service import ExperimentError
from maef_api.ledger import MIGRATIONS, Ledger, UnknownExperiment, _split
from maef_api.models import SlotKey
from maef_api.scoring import REGISTRY, MetricDef, latest
from maef_api.scoring.registry import ScoreRow
from test_experiment_cli import fake, http, token_for  # noqa: F401  (fake is a fixture)
from test_experiment_store import ARMS, admit

REPO = Path(__file__).resolve().parent.parent
GOLDEN = Path(__file__).parent / "fixtures" / "reports"
EXAMPLE = REPO / "docs" / "experiments"
EXAMPLE_NOTE = "_This example was generated from fake data (a test fixture): the numbers mean nothing._\n\n"
UPDATE = os.environ.get("MAEF_UPDATE_GOLDEN") == "1"
FIXED_ID = "report-demo-000000000000"
FIXED_TIME = "2026-12-13T00:00:00+00:00"
GOLDEN_BOOT = 2000
SPLITS = {"validation": [1, 2], "test": [3, 4]}


def success_value(arm: str, seed: int, noise: int, repeat: int) -> float:
    """Arm b is clearly better on `success`; `turns` is identical in both arms."""
    if arm == "a":
        return 1.0 if repeat == 1 and (seed + noise) % 2 == 0 else 0.0
    return 0.0 if (seed, noise, repeat) == (4, 1, 2) else 1.0


def build_experiment(
    store: Ledger,
    *,
    seeds=(1, 2, 3, 4),
    noises=(0, 1),
    repeats=2,
    splits=SPLITS,
    split=None,
    metrics=("success", "turns", "style"),
    fate=None,
    finish=True,
    served=None,
) -> str:
    """Two arms x seeds x noises x repeats, filled through the ledger (no worker, no model). `fate(arm, seed,
    noise, repeat)` is "ok" (default), "fail" (the agent ran out of turns), "infra" (lost, no retry),
    "retry" (lost once, then ok), "abandon" (ok, then abandoned) or "skip" (never run). `served(arm, seed, noise,
    repeat)` returns one `served` dict per turn (a model.response event each) or None for no such events."""
    store.ensure_account("default", 100_000_000)
    data = {
        "schema_version": "maef.dev/v1alpha1",
        "id": "agents-ab",
        "question": "Does B beat A?",
        "arms": {"a": {"agent": "research-analyst"}, "b": {"agent": "research-analyst@tight"}},
        "task": {"family": "arith", "noise_levels": list(noises), "seeds": list(seeds)},
        "repeats": repeats,
        "metrics": list(metrics),
        "ceiling_usd": 5.0,
        "splits": splits,
        **({"split": split} if split is not None else {}),
    }
    spec = ExperimentSpec.model_validate(data)
    exp = store.create_experiment(
        spec,
        yaml.safe_dump(data).encode(),
        arms=ARMS,
        planned=plan_runs(spec),
        git_rev="abc1234def56",
        created_by="t",
        shuffle_seed=7,
    )
    version = {m: latest(m).version for m in ("success", "turns")}
    for p in plan_runs(spec):
        kind = fate(p.arm, p.seed, p.noise, p.repeat) if fate else "ok"
        key = SlotKey(experiment_id=exp, arm=p.arm, seed=p.seed, noise=p.noise, repeat=p.repeat)
        if kind == "skip":
            continue
        variant = "tight" if p.arm == "b" else None
        if kind in ("infra", "retry"):
            lost = admit(store, key, variant=variant)
            store.settle(lost, tokens_used=1, status="failed", terminal_reason="worker_lost")
            if kind == "infra":
                continue
            store.add_attempt(key)
        run_id = admit(store, key, variant=variant)
        store.append(
            run_id,
            "usage.recorded",
            {"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.01 if p.arm == "a" else 0.02},
        )
        for turn, got in enumerate(served(p.arm, p.seed, p.noise, p.repeat) or [] if served else [], start=1):
            store.append(run_id, "model.response", {"turn": turn, "served": got})
        failed = kind == "fail"
        store.settle(
            run_id,
            tokens_used=110,
            status="failed" if failed else "succeeded",
            terminal_reason="turns_exhausted" if failed else "completed",
        )
        value = success_value(p.arm, p.seed, p.noise, p.repeat)
        store.record_run_scores(
            run_id,
            [
                ScoreRow("success", version["success"], value, None, FIXED_TIME),
                ScoreRow("turns", version["turns"], 2.0, None, FIXED_TIME),
            ],
        )
        style = 3.0 if p.arm == "a" else 3.5 + 0.1 * p.seed
        if "style" in metrics and style:
            store.record_scores(exp, run_id, {"style": style}, "judge")
        if kind == "abandon":
            store.abandon_slot(key)
    if finish:
        store.set_experiment_status(exp, "finished")
    return exp


@pytest.fixture
def store(ledger_target):
    return Ledger(ledger_target("report.db"))


def build(store, exp, **kw) -> rep.ExperimentReport:
    kw = {"n_boot": GOLDEN_BOOT, "generated_at": FIXED_TIME} | kw
    return rep.build_report(store, InMemoryArtifactStore(), exp, **kw)


def _served(model_id=None, provider=None, fingerprint=None):
    return {"model_id": model_id, "provider": provider, "system_fingerprint": fingerprint, "route": None}


def golden_served(arm, seed, noise, repeat):
    """Arm a is served by one model all through; in arm b one run switches provider between its two turns."""
    if arm == "a":
        return [_served("model-a", None, "fp-1")] * 2
    if (seed, noise, repeat) == (2, 0, 1):
        return [_served("model-b", "Alpha"), _served("model-b", "Beta")]
    return [_served("model-b", "Alpha")] * 2


def golden_report(store) -> rep.ExperimentReport:
    """The fixture experiment's report with its random id replaced, so its text is the same every time."""
    exp = build_experiment(store, served=golden_served)
    return build(store, exp).model_copy(update={"experiment_id": FIXED_ID})


def check_golden(path: Path, text: str) -> None:
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert path.read_text(encoding="utf-8") == text, f"{path} is stale: rerun with MAEF_UPDATE_GOLDEN=1"


# --- the report as a whole ---


def test_experiment_report_matches_the_golden_files(store):
    report = golden_report(store)
    check_golden(GOLDEN / "report.json", rep.to_json(report))
    check_golden(GOLDEN / "report.md", rep.render_markdown(report))


def test_experiment_report_example_docs_match_what_the_generator_produces_now(store):
    report = golden_report(store)
    check_golden(EXAMPLE / "example-report.json", rep.to_json(report))
    check_golden(EXAMPLE / "example-report.md", EXAMPLE_NOTE + rep.render_markdown(report))


def test_experiment_report_json_matches_the_schema_and_has_no_nan(store):
    report = golden_report(store)
    data = report.model_dump(mode="json")
    schema = json.loads((REPO / "schemas" / "experiment-report.schema.json").read_text())
    jsonschema.validate(data, schema)
    json.dumps(data, allow_nan=False)
    assert json.loads(rep.to_json(report)) == data
    assert "NaN" not in rep.to_json(report) and "Infinity" not in rep.to_json(report)


def test_experiment_report_fixture_gives_directional_verdicts(store):
    report = golden_report(store)
    by_metric = {c.metric: c for c in report.comparisons}
    assert report.baseline_arm == "a" and report.arms_order == ["a", "b"]
    assert report.metric_versions == {"success": 2, "turns": 1, "style": None}
    assert by_metric["success"].verdict == "better" and by_metric["success"].n_pairs == 8
    assert by_metric["turns"].zero_variance and by_metric["turns"].verdict == "within_noise"
    assert by_metric["success"].risk_difference is not None and by_metric["turns"].risk_difference is None
    assert report.metric_info["success"].binary and report.metric_info["success"].higher_is_better is True
    assert not report.metric_info["style"].binary and report.metric_info["style"].higher_is_better is None
    assert by_metric["style"].verdict in ("higher", "within_noise")
    assert report.served_model.status == "recorded" and set(report.served_model.by_arm) == {"a", "b"}
    assert report.boot_seed == 7 and report.n_boot == GOLDEN_BOOT  # the boot seed is the experiment's shuffle seed
    assert [w for w in report.warnings if "fewer than 6" in w and not w.startswith("split")] == []


def test_experiment_report_is_reproducible_and_leaves_the_ledger_alone(store):
    exp = build_experiment(store)
    first = build(store, exp)
    runs_before = len(store.run_ids_of_experiment(exp))
    assert build(store, exp) == first
    assert len(store.run_ids_of_experiment(exp)) == runs_before
    assert build(store, exp, boot_seed=99).boot_seed == 99
    with pytest.raises(ExperimentError) as err:
        build(store, "nope")
    assert err.value.status == 404


def test_experiment_report_markdown_is_deterministic_and_rounds_for_display_only(store):
    report = golden_report(store)
    text = rep.render_markdown(report)
    assert text == rep.render_markdown(report)
    assert text.startswith("# Does B beat A?\n")
    for heading in ("## Arms", "## Comparisons against the baseline", "## By split", "## Losses", "## Cost"):
        assert heading in text
    assert "success@2" in text and "a (baseline)" in text and "abc1234def5" in text
    assert "> **Warnings**" in text and text.index("> **Warnings**") < text.index("## Arms")
    # 3 significant digits, no exponent, a Unicode minus
    assert [rep._num(x) for x in (1234.5, 0.123456, 0.75, 110.0, 0.0, -0.5, 0.000123456)] == [
        "1230",
        "0.123",
        "0.75",
        "110",
        "0",
        rep.MINUS + "0.5",
        "0.000123",
    ]
    assert rep._num(None) == "n/a" and rep._signed(0.5) == "+0.5" and rep._signed(-0.5) == rep.MINUS + "0.5"
    assert report.comparisons[0].diff.mean is not None
    assert "0.6000000" not in text  # the JSON keeps full precision, the Markdown does not


# --- rescoring ---


def test_experiment_report_rescore_changes_versions_and_values_without_running_anything(store, monkeypatch):
    exp = build_experiment(store)
    before = build(store, exp)
    assert before.metric_versions["turns"] == 1 and before.arms["a"]["turns"].mean == 2.0
    runs_before = len(store.list())
    monkeypatch.setitem(
        REGISTRY, ("turns", 2), MetricDef("turns", 2, "efficiency", "count", False, "v2", lambda _data: 5.0)
    )
    after = build(store, exp)  # the report scores the runs that lack the latest version, from stored data only
    assert after.metric_versions["turns"] == 2 and after.metric_info["turns"].version == 2
    assert after.arms["a"]["turns"].mean == 5.0 and after.arms["b"]["turns"].mean == 5.0
    assert len(store.list()) == runs_before
    assert {v["version"] for v in store.scores_for_runs(store.run_ids_of_experiment(exp), ["turns"]).values()} == {2}
    assert {r["version"] for rid in store.run_ids_of_experiment(exp)[:1] for r in store.run_scores(rid)} >= {1, 2}


# --- splits ---


def test_experiment_report_by_split_has_its_own_comparisons_per_split(store):
    report = build(store, build_experiment(store))
    assert report.by_split is not None and set(report.by_split) == {"validation", "test"}
    for name, part in report.by_split.items():
        assert part.seeds == SPLITS[name]
        assert {c.metric for c in part.comparisons} == {"success", "turns", "style"}
        assert all(c.n_pairs == 4 for c in part.comparisons)  # two seeds x two noise levels
        assert all(c.p_adjusted is not None and c.p_adjusted >= (c.p_value or 0) for c in part.comparisons)
        assert set(part.arms) == {"a", "b"}
    assert any(w.startswith("split validation: fewer than 6") for w in report.warnings)
    plain = build(store, build_experiment(store, splits=None))
    assert plain.by_split is None


def test_experiment_report_by_noise_covers_outcome_metrics_only(store):
    report = build(store, build_experiment(store))
    assert list(report.by_noise) == ["success"]
    assert list(report.by_noise["success"]) == ["0", "1"]
    cell = report.by_noise["success"]["0"]["a"]
    assert cell.n == 8 and cell.mean == pytest.approx(0.25)


# --- losses and cost ---


def test_experiment_report_losses_and_cost_are_counted_and_losses_are_not_observed(store):
    def fate(arm, seed, noise, repeat):
        return {
            ("a", 1, 0, 1): "infra",
            ("a", 1, 0, 2): "retry",
            ("b", 2, 0, 1): "fail",
            ("b", 3, 1, 2): "abandon",
            ("b", 4, 0, 1): "skip",
        }.get((arm, seed, noise, repeat), "ok")

    exp = build_experiment(store, fate=fate, finish=False)
    report = build(store, exp)
    a, b = report.losses.by_arm["a"], report.losses.by_arm["b"]
    assert (a.infrastructure_losses, a.abandoned, a.agent_failures) == (2, 0, 0)  # both attempts count
    assert (b.infrastructure_losses, b.abandoned, b.agent_failures) == (0, 1, 1)
    assert report.losses.total.infrastructure_losses == 2 and report.losses.total.abandoned == 1
    # arm a: 16 slots, one lost for good (not observed), one retried (observed once); arm b: 16 slots, one
    # abandoned and one never run. The agent failure is the agent's own outcome, so it is observed.
    assert report.arms["a"]["success"].n_obs == 15 and report.arms["b"]["success"].n_obs == 14
    # spend counts every run that used tokens, the abandoned one included; the lost attempts had no usage
    assert report.cost.by_arm_usd["a"] == pytest.approx(0.15) and report.cost.by_arm_usd["b"] == pytest.approx(0.30)
    assert report.cost.spent_usd == pytest.approx(0.45)
    assert report.cost.ceiling_usd == 5.0 and report.cost.stopped_on_ceiling is False
    store.set_experiment_status(exp, "stopped", "ceiling")
    assert build(store, exp).cost.stopped_on_ceiling is True


# --- warnings ---


def test_experiment_report_warns_about_few_instances_missing_data_and_unfinished(store):
    exp = build_experiment(store, seeds=(1, 2), noises=(0,), splits=None, metrics=("success", "style", "other"))
    report = build(store, exp)
    assert report.warnings.count(rep.STATISTICS_NOTE) == 1
    assert "no data for metric other" in report.warnings and "no data for metric style" not in report.warnings
    assert rep.UNFINISHED_NOTE not in report.warnings
    open_ = build(store, build_experiment(store, finish=False))
    assert open_.warnings[0] == "report on an unfinished experiment"
    assert "> - report on an unfinished experiment" in rep.render_markdown(open_)
    empty = build(store, build_experiment(store, fate=lambda *_: "skip"))
    assert {"no data for metric success", "no data for metric turns"} <= set(empty.warnings)
    json.dumps(empty.model_dump(mode="json"), allow_nan=False)  # no data is None, never NaN


# --- storage ---


def test_experiment_report_is_stored_listed_and_downloadable_by_digest(store):
    exp = build_experiment(store)
    artifacts = InMemoryArtifactStore()
    report = rep.build_report(store, artifacts, exp, n_boot=200, generated_at=FIXED_TIME)
    stored_now = rep.store_report(store, artifacts, report)
    digests = {f: d for f, (d, _t) in stored_now.items()}
    assert set(digests) == {"json", "md"}
    assert artifacts.read(digests["json"]) == rep.to_json(report).encode()
    assert artifacts.read(digests["md"]) == rep.render_markdown(report).encode()
    rep.store_report(store, artifacts, report)  # the same bytes: nothing new
    listed = store.experiment_reports(exp)
    assert sorted((r["format"], r["digest"]) for r in listed) == sorted((f, d) for f, d in digests.items())
    assert listed[0]["metric_versions"] == {"success": 2, "turns": 1, "style": None}
    assert store.experiment_report_by_digest(digests["md"]) == {"experiment_id": exp, "format": "md"}
    assert store.experiment_report_by_digest("sha256:" + "0" * 64) is None
    with pytest.raises(UnknownExperiment):
        store.record_experiment_report("nope", digests["md"], "md", {})


def test_experiment_report_table_and_migrations_on_both_backends(store, tmp_path):
    assert len(MIGRATIONS) == 20 and len(PG_MIGRATIONS) == 13
    exp = build_experiment(store, seeds=(1,), noises=(0,), repeats=1, splits=None)
    store.record_experiment_report(exp, "sha256:" + "a" * 64, "json", {"m": 1, "x": None})
    store.record_experiment_report(exp, "sha256:" + "a" * 64, "json", {"m": 2})  # idempotent: the first row stays
    (row,) = store.experiment_reports(exp)
    assert row["metric_versions"] == {"m": 1, "x": None} and row["format"] == "json" and row["created_at"]
    assert store.experiment_reports("nope") == []


def test_experiment_report_table_exists_after_migrating_a_v14_sqlite_database(tmp_path):
    path = tmp_path / "v14.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(MIGRATIONS[:14], start=1):
        for statement in _split(script):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version={n}")
    conn.close()
    Ledger(path)
    with sqlite3.connect(path) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert {r[1] for r in check.execute("PRAGMA table_info(experiment_reports)")} == {
            "experiment_id",
            "digest",
            "format",
            "content_digest",
            "metric_versions",
            "created_at",
        }
        assert {r[1] for r in check.execute("PRAGMA index_list(experiment_reports)")} >= {
            "experiment_reports_experiment"
        }


# --- the API and the CLI ---


def test_experiment_report_routes_need_only_the_read_scope_and_serve_stored_bytes(fake):
    code, _out, err = fake.run()
    assert code == 0, err
    exp_id = fake.only_experiment()
    reader = http(fake.api, token_for(fake.api, "read"))
    runner = http(fake.api, token_for(fake.api, "runs:write"))
    for path in ("/report", "/report?format=md", "/reports"):
        assert reader.get(f"/api/v1/experiments/{exp_id}{path}").status_code == 200, path
        assert runner.get(f"/api/v1/experiments/{exp_id}{path}").status_code == 403, path
    as_json = reader.get(f"/api/v1/experiments/{exp_id}/report")
    assert as_json.json()["experiment_id"] == exp_id and "comparisons" in as_json.json()
    as_md = reader.get(f"/api/v1/experiments/{exp_id}/report?format=md")
    assert as_md.headers["content-type"].startswith("text/markdown") and as_md.text.startswith("# ")
    assert reader.get(f"/api/v1/experiments/{exp_id}/report?format=pdf").status_code == 422
    stored = reader.get(f"/api/v1/experiments/{exp_id}/reports").json()
    assert {r["format"] for r in stored} == {"json", "md"} and all(r["created_at"] for r in stored)
    for r in stored:  # the download goes through the artifact route, which serves stored reports too
        got = reader.get(f"/api/v1/artifacts/{r['digest']}")
        assert got.status_code == 200
        assert got.content == main.artifacts.read(r["digest"])
    md = next(r for r in stored if r["format"] == "md")
    assert reader.get(f"/api/v1/artifacts/{md['digest']}").text.startswith("# ")
    assert reader.get("/api/v1/artifacts/sha256:" + "0" * 64).status_code == 404
    assert reader.get("/api/v1/experiments/nope/reports").status_code == 404


def test_experiment_report_cli_prints_the_markdown_after_an_end_to_end_run(fake, capsys):
    code, _out, err = fake.run()
    assert code == 0, err
    exp_id = fake.only_experiment()
    capsys.readouterr()
    assert cli_main(["experiment", "report", exp_id], client=fake.client) == 0
    text = capsys.readouterr().out
    assert text.startswith("# Does the skill help?")
    assert "## Comparisons against the baseline" in text and "with-skill (baseline)" in text
    assert "without-skill vs with-skill on tokens_total" in text  # each comparison's wording sentence
    assert cli_main(["experiment", "report", exp_id, "--format", "md"], client=fake.client) == 0
    assert capsys.readouterr().out.startswith("# Does the skill help?")
    assert cli_main(["experiment", "report", exp_id, "--format", "json"], client=fake.client) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["experiment_id"] == exp_id and data["metric_versions"]["hidden_pass_rate"] == 2
    assert cli_main(["experiment", "report", "missing"], client=fake.client) == 1


# --- storing only what changed ---


def test_experiment_report_unchanged_data_is_stored_once_and_the_stored_copy_is_returned(store, monkeypatch):
    exp = build_experiment(store)
    artifacts = InMemoryArtifactStore()
    first = rep.build_report(store, artifacts, exp, n_boot=200, generated_at="2026-01-01T00:00:00+00:00")
    second = rep.build_report(store, artifacts, exp, n_boot=200, generated_at="2026-01-02T00:00:00+00:00")
    assert rep.content_digest(first) == rep.content_digest(second)
    one = rep.store_report(store, artifacts, first)
    two = rep.store_report(store, artifacts, second)
    assert two == one and "2026-01-01" in two["md"][1]  # the stored copy, with its own generated_at
    assert len(store.experiment_reports(exp)) == 2  # one json + one md

    # a bumped metric version changes the content: a second report is stored
    monkeypatch.setitem(
        REGISTRY, ("turns", 2), MetricDef("turns", 2, "efficiency", "count", False, "v2", lambda _d: 5.0)
    )
    third = rep.build_report(store, artifacts, exp, n_boot=200, generated_at="2026-01-03T00:00:00+00:00")
    rep.store_report(store, artifacts, third)
    assert len(store.experiment_reports(exp)) == 4
    rep.store_report(store, artifacts, third)
    assert len(store.experiment_reports(exp)) == 4


def test_experiment_report_a_new_finished_run_stores_a_new_report(store):
    exp = build_experiment(
        store, fate=lambda a, s, n, r: "skip" if (a, s, n, r) == ("b", 4, 1, 2) else "ok", finish=False
    )
    artifacts = InMemoryArtifactStore()
    rep.store_report(store, artifacts, rep.build_report(store, artifacts, exp, n_boot=200))
    rep.store_report(store, artifacts, rep.build_report(store, artifacts, exp, n_boot=200))
    assert len(store.experiment_reports(exp)) == 2
    key = SlotKey(experiment_id=exp, arm="b", seed=4, noise=1, repeat=2)
    run_id = admit(store, key, variant="tight")
    store.settle(run_id, tokens_used=1, status="succeeded", terminal_reason="completed")
    rep.store_report(store, artifacts, rep.build_report(store, artifacts, exp, n_boot=200))
    assert len(store.experiment_reports(exp)) == 4


def test_experiment_report_polling_the_route_stores_one_report(fake):
    code, _out, err = fake.run()
    assert code == 0, err
    exp_id = fake.only_experiment()
    reader = http(fake.api, token_for(fake.api, "read"))
    bodies = [reader.get(f"/api/v1/experiments/{exp_id}/report?format=md").text for _ in range(3)]
    assert len(set(bodies)) == 1
    reader.get(f"/api/v1/experiments/{exp_id}/report")
    assert len(reader.get(f"/api/v1/experiments/{exp_id}/reports").json()) == 2


def test_experiment_report_arm_stats_use_common_instances_in_any_arm_order():
    from maef_api.experiments.stats import Observation

    def obs_for(arm, shift, skip=()):
        return [
            Observation(arm, seed, 0, rep_no, float(seed) + shift + 0.1 * rep_no)
            for seed in range(1, 9)
            for rep_no in (1, 2)
            if seed not in skip
        ]

    obs = {"m": obs_for("a", 0.0) + obs_for("b", 1.0) + obs_for("c", 2.0, skip=(3,))}
    info = {"m": (True, False)}
    first, comps1 = rep._family(obs, ["a", "b", "c"], info, n_boot=300, seed=5)
    second, _ = rep._family(obs, ["a", "c", "b"], info, n_boot=300, seed=5)
    assert first["a"] == second["a"] and first["b"] == second["b"] and first["c"] == second["c"]
    cell = first["a"]["m"]
    assert cell.n_common_instances == cell.n_instances == 7 and cell.dropped_from_common == 1 and cell.n_obs == 14
    assert {c.arm: c.n_pairs for c in comps1} == {"b": 8, "c": 7}  # comparisons stay pairwise
    assert cell.mean == pytest.approx(sum(s + 0.15 for s in (1, 2, 4, 5, 6, 7, 8)) / 7)


def test_experiment_report_markdown_takes_the_interval_level_from_the_report(store):
    report = golden_report(store).model_copy(update={"ci": 0.9})
    text = rep.render_markdown(report)
    assert "mean [90% CI]" in text and "diff [90% CI]" in text
