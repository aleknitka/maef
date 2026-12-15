"""`maef experiment results` and `maef_api.analysis` (U.6): the runs as a table, and the report's effect recomputed."""

# ruff: noqa: F811  (the `fake` fixture is imported from test_experiment_cli)
import csv
import io
import json
import tarfile

import pytest

from maef_api import analysis
from maef_api.artifacts import InMemoryArtifactStore
from maef_api.cli import main as cli_main
from maef_api.experiments import report as rep
from maef_api.experiments import results
from maef_api.experiments.splits import HEADLINE_SPLITS
from test_experiment_cli import fake  # noqa: F401  (a fixture)
from test_experiment_report import build_experiment, store  # noqa: F401  (store is a fixture)

pd = pytest.importorskip("pandas")


def table_of(store, exp):
    return results.build_table(store, InMemoryArtifactStore(), exp)


def frame(table):
    return pd.DataFrame(table["rows"], columns=table["columns"])


def test_results_columns_rows_and_metric_versions(store):
    exp = build_experiment(store, fate=lambda arm, seed, noise, repeat: "retry" if (arm, seed) == ("a", 1) else "ok")
    table = table_of(store, exp)
    cols = table["columns"]
    assert cols[:5] == ["experiment_id", "run_id", "arm", "agent", "variant"]
    assert {"success", "turns", "style", "metric_versions", "tokens_in", "reported_cost_usd", "counted"} <= set(cols)
    assert len(cols) == len(set(cols))
    rows = table["rows"]
    assert len(rows) == 2 * 4 * 2 * 2 + 2 * 2 * 1  # every planned run, plus the first attempts that were lost
    keys = [(r["arm"], r["seed"], r["noise"], r["repeat"], r["attempt"]) for r in rows]
    assert keys == sorted(keys)  # arms a, b in spec order, then seed, noise, repeat, attempt
    lost = [r for r in rows if r["ending_class"] == "infrastructure"]
    assert lost and all(not r["counted"] and r["success"] is None and r["ending"] == "worker_lost" for r in lost)
    ok = next(r for r in rows if r["arm"] == "b" and r["counted"])
    assert (ok["agent"], ok["variant"], ok["task_family"], ok["ending"]) == (
        "research-analyst",
        "tight",
        "arith",
        "completed",
    )
    assert json.loads(ok["metric_versions"])["style"] is None and json.loads(ok["metric_versions"])["success"] >= 1
    assert (ok["tokens_in"], ok["tokens_out"], ok["reported_cost_usd"]) == (100, 10, 0.02)
    assert ok["style"] == pytest.approx(3.5 + 0.1 * ok["seed"])
    assert ok["split"] in ("validation", "test", "dev", "train")


def test_results_render_is_deterministic_and_parses(store):
    table = table_of(store, build_experiment(store))
    text = results.to_csv(table)
    assert text == results.to_csv(table)
    parsed = list(csv.reader(io.StringIO(text)))
    assert parsed[0] == table["columns"] and len(parsed) == len(table["rows"]) + 1
    lines = results.to_jsonl(table).splitlines()
    assert list(json.loads(lines[0])) == table["columns"]
    assert json.loads(results.render(table, "json")) == table


def test_metric_named_like_a_column_gets_a_prefix():
    assert results.metric_column("seed") == "metric:seed"
    assert results.metric_column("success") == "success"


@pytest.mark.parametrize("fate", [None, "mixed"])
def test_paired_effect_equals_the_reports_effect_on_every_split_and_the_headline(store, fate):
    def mixed(arm, seed, noise, repeat):
        return {(1, 0, 1): "fail", (2, 1, 2): "infra", (3, 0, 1): "retry", (4, 0, 2): "abandon", (4, 1, 1): "skip"}.get(
            (seed, noise, repeat), "ok"
        )

    exp = build_experiment(store, fate=mixed if fate else None)
    report = rep.build_report(store, InMemoryArtifactStore(), exp, n_boot=300)
    df = frame(table_of(store, exp))
    for metric in ("success", "turns", "style"):
        for name, part in (report.by_split or {}).items():
            comp = next(c for c in part.comparisons if c.metric == metric)
            got = analysis.paired_effect(df, metric, "a", "b", split=name)
            assert got["n_pairs"] == comp.n_pairs
            assert got["mean_diff"] == pytest.approx(comp.diff.mean, abs=1e-12)
        held = df[df["split"].isin(HEADLINE_SPLITS)]
        comp = next(c for c in report.comparisons if c.metric == metric)
        got = analysis.paired_effect(held, metric, "a", "b")
        assert got["n_pairs"] == comp.n_pairs
        assert got["mean_diff"] == pytest.approx(comp.diff.mean, abs=1e-12)
        assert got["mean_other"] == pytest.approx(report.arms["b"][metric].mean, abs=1e-12)


def test_paired_effect_names_a_missing_metric(store):
    df = frame(table_of(store, build_experiment(store)))
    with pytest.raises(analysis.AnalysisError, match="no column 'nope'"):
        analysis.paired_effect(df, "nope", "a", "b")


# --- through the CLI, the API and the bundle ---


@pytest.fixture
def finished(fake):
    code, _out, err = fake.run()
    assert code == 0, err
    return fake, fake.only_experiment()


def run_cli(fake, *argv, capsys):
    code = cli_main(["experiment", "results", *argv], client=fake.client)
    return code, capsys.readouterr()


def test_cli_results_csv_to_stdout_jsonl_and_file(finished, capsys, tmp_path):
    fake, exp = finished
    code, got = run_cli(fake, exp, capsys=capsys)
    assert code == 0
    rows = list(csv.DictReader(io.StringIO(got.out)))
    assert len(rows) == 8 and {r["experiment_id"] for r in rows} == {exp} and rows[0]["counted"] == "true"
    code, again = run_cli(fake, exp, capsys=capsys)
    assert again.out == got.out  # deterministic
    out = tmp_path / "r.jsonl"
    code, _ = run_cli(fake, exp, "--format", "jsonl", "-o", str(out), capsys=capsys)
    assert code == 0 and len(out.read_text().splitlines()) == 8
    assert fake.client.experiment_results(exp)["columns"] == list(rows[0])


def test_cli_results_parquet(finished, capsys, tmp_path):
    pytest.importorskip("pyarrow")
    fake, exp = finished
    out = tmp_path / "r.parquet"
    assert run_cli(fake, exp, "--format", "parquet", "-o", str(out), capsys=capsys)[0] == 0
    assert len(pd.read_parquet(out)) == 8
    code, got = run_cli(fake, exp, "--format", "parquet", capsys=capsys)
    assert code == 2 and "-o" in got.err


def test_cli_results_parquet_without_pyarrow_says_which_extra(finished, capsys, tmp_path, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "pyarrow", None)
    fake, exp = finished
    code, got = run_cli(fake, exp, "--format", "parquet", "-o", str(tmp_path / "r.parquet"), capsys=capsys)
    assert code == 2 and "[analysis]" in got.err


def test_results_endpoint_formats(finished):
    fake, exp = finished
    status, _headers, data = fake.client._t.request("GET", f"/api/v1/experiments/{exp}/results?format=csv")
    assert status == 200 and data.decode().startswith("experiment_id,run_id,arm")
    status, _, data = fake.client._t.request("GET", f"/api/v1/experiments/{exp}/results?format=jsonl")
    assert len(data.decode().splitlines()) == 8
    status, _, _ = fake.client._t.request("GET", "/api/v1/experiments/nope/results")
    assert status == 404


def test_bundle_has_results_csv_and_load_experiment_reads_folder_and_tarball(finished, tmp_path):
    fake, exp = finished
    api_table = fake.client.experiment_results(exp)
    folder = tmp_path / "bundle"
    assert cli_main(["experiment", "export", exp, "-o", str(folder)], client=fake.client) == 0
    assert (folder / "results.csv").read_text() == results.to_csv(api_table)
    tar = tmp_path / "b.tar.gz"
    assert cli_main(["experiment", "export", exp, "-o", str(tar)], client=fake.client) == 0
    with tarfile.open(tar) as t:
        assert f"{exp}/results.csv" in t.getnames()
    from_dir, from_tar = analysis.load_experiment(folder), analysis.load_experiment(tar)
    assert len(from_dir) == 8 and from_dir.equals(from_tar)
    assert list(from_dir.columns) == api_table["columns"]
    assert from_dir["counted"].dtype == bool
    first = api_table["rows"][0]
    assert from_dir.iloc[0]["run_id"] == first["run_id"] and from_dir.iloc[0]["seed"] == first["seed"]


def test_load_experiment_from_the_api(finished, monkeypatch):
    fake, exp = finished
    monkeypatch.setattr("maef_api.client.HttpTransport", lambda *a, **kw: fake.api.transport)
    df = analysis.load_experiment(exp, api_url="http://x", token="t")
    assert len(df) == 8
    with pytest.raises(analysis.AnalysisError, match="could not read experiment"):
        analysis.load_experiment("nope")
