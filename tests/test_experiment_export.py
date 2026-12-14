"""`maef experiment export` (5.1): a deterministic, self-contained bundle in open formats; secrets never leave."""

import csv
import hashlib
import io
import json
import tarfile

import pytest
import yaml

from maef_api import main
from maef_api.cli import main as cli_main
from maef_api.client import MaefClientError
from maef_api.experiments import export as exp_export
from test_experiment_cli import fake  # noqa: F401  # the fixture

PLANTED = "sk-or-PLANTED0123456789abcdef"
OPEN_SUFFIXES = (".md", ".json", ".jsonl", ".csv", ".yaml", ".yml", ".cff", "SHA256SUMS")


@pytest.fixture
def finished(fake):  # noqa: F811
    code, _out, err = fake.run()
    assert code == 0, err
    return fake, fake.only_experiment()


def read_dir(root) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def read_tar(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return {m.name.partition("/")[2]: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


def export_dir(fake, exp, root, *flags) -> int:  # noqa: F811
    return cli_main(["experiment", "export", exp, "-o", str(root), *flags], client=fake.client)


def test_export_bundle_has_every_file_in_open_formats(finished, tmp_path):
    fake, exp = finished  # noqa: F811
    assert export_dir(fake, exp, tmp_path / "out") == 0
    files = read_dir(tmp_path / "out")
    for name in ("README.md", "spec.yaml", "experiment.json", "scores.csv", "report.md", "report.json", "SHA256SUMS"):
        assert name in files
    detail = fake.client.experiment_get(exp)
    run_ids = {s["run_id"] for s in detail["slots"]}
    assert len(run_ids) == 8
    for run_id in run_ids:
        assert f"runs/{run_id}/manifest.json" in files and f"runs/{run_id}/events.jsonl" in files
        events = [json.loads(line) for line in files[f"runs/{run_id}/events.jsonl"].decode().splitlines()]
        assert [e["seq"] for e in events] == sorted(e["seq"] for e in events) and events
    assert files["spec.yaml"].decode() == fake.client.experiment_spec(exp)
    record = json.loads(files["experiment.json"])
    assert record["id"] == exp and len(record["slots"]) == 8 and "split" in record["slots"][0]
    digests = {p.split("/")[1] for p in files if p.startswith("definitions/")}
    assert digests and all(f"definitions/{d}/agent.yaml" in files for d in digests)
    assert any(p.startswith("profiles/models/") for p in files)
    readme = files["README.md"].decode()
    assert "sha256sum -c SHA256SUMS" in readme and exp in readme and record["spec_digest"] in readme
    for path in files:  # only standard formats, plus artifacts under artifacts/
        assert path.endswith(OPEN_SUFFIXES) or "/artifacts/" in path, path
    for path, data in files.items():
        if path.endswith((".yaml", ".yml")):
            yaml.safe_load(data)
        elif path.endswith(".json"):
            json.loads(data)
        elif path.endswith(".jsonl"):
            [json.loads(line) for line in data.decode().splitlines()]


def test_export_is_byte_identical_for_the_folder_and_the_tarball(finished, tmp_path):
    fake, exp = finished  # noqa: F811
    assert export_dir(fake, exp, tmp_path / "a") == 0 and export_dir(fake, exp, tmp_path / "b") == 0
    assert read_dir(tmp_path / "a") == read_dir(tmp_path / "b")
    one, two = tmp_path / "one.tar.gz", tmp_path / "two.tgz"
    assert export_dir(fake, exp, one) == 0 and export_dir(fake, exp, two) == 0
    assert one.read_bytes() == two.read_bytes()
    assert read_tar(one.read_bytes()) == read_dir(tmp_path / "a")
    with tarfile.open(one, "r:gz") as tar:
        names = [m.name for m in tar.getmembers()]
        assert names == sorted(names)
        assert {(m.mtime, m.uid, m.gid, m.uname, m.gname) for m in tar.getmembers()} == {(0, 0, 0, "", "")}
        assert {m.mode for m in tar.getmembers()} == {0o644, 0o755}
    assert one.read_bytes()[4:8] == b"\0\0\0\0" and one.read_bytes()[3] == 0  # gzip: no mtime, no file name


def test_export_checksums_verify_and_catch_a_change(finished):
    fake, exp = finished  # noqa: F811
    files = read_tar(fake.client.experiment_export(exp))
    assert exp_export.verify_checksums(files) == []
    listed = [line.split("  ", 1) for line in files["SHA256SUMS"].decode().splitlines()]
    assert [p for _, p in listed] == sorted(p for p in files if p != "SHA256SUMS")
    for digest, path in listed:
        assert hashlib.sha256(files[path]).hexdigest() == digest
    files["spec.yaml"] += b"x"
    assert exp_export.verify_checksums(files) == ["spec.yaml"]


def test_export_scores_csv_parses_and_counts_rows(finished):
    fake, exp = finished  # noqa: F811
    files = read_tar(fake.client.experiment_export(exp))
    raw = files["scores.csv"]
    assert b"\r" not in raw
    rows = list(csv.reader(io.StringIO(raw.decode())))
    assert tuple(rows[0]) == exp_export.SCORE_COLUMNS
    expected = sum(
        len(fake.api.ledger.run_scores(s["run_id"], latest_only=True)) for s in fake.client.experiment_get(exp)["slots"]
    )
    assert len(rows) - 1 == expected > 0
    assert all(len(r) == len(rows[0]) for r in rows)
    assert {r[0] for r in rows[1:]} == {exp} and all("@" in r[9] for r in rows[1:])


def test_export_api_route_returns_the_cli_bytes(finished, tmp_path):
    fake, exp = finished  # noqa: F811
    target = tmp_path / "cli.tar.gz"
    assert export_dir(fake, exp, target) == 0
    assert fake.client.experiment_export(exp) == target.read_bytes()


def test_export_refuses_a_planted_secret_in_an_event_and_an_artifact_and_redacts_on_request(
    finished, tmp_path, monkeypatch
):
    fake, exp = finished  # noqa: F811
    monkeypatch.setenv("OPENROUTER_API_KEY", PLANTED)
    clean = read_tar(fake.client.experiment_export(exp))  # an env secret that is not in the data is no problem
    assert not any(PLANTED.encode() in data for data in clean.values())
    run_ids = sorted({s["run_id"] for s in fake.client.experiment_get(exp)["slots"]})
    ledger = fake.api.ledger
    ledger.append(run_ids[0], "agent.note", {"text": f"the key is {PLANTED}"})
    ref = main.artifacts.put(f"token={PLANTED}\n".encode(), name="leak.txt", mime="text/plain")
    ledger.add_artifact(run_ids[1], None, ref)

    with pytest.raises(MaefClientError) as caught:
        fake.client.experiment_export(exp)
    assert caught.value.status == 409 and caught.value.code == "export_contains_secret"
    assert PLANTED not in str(caught.value)
    assert f"runs/{run_ids[0]}/events.jsonl" in str(caught.value) and run_ids[1] in str(caught.value)
    assert export_dir(fake, exp, tmp_path / "refused") == 1
    assert not (tmp_path / "refused").exists()

    assert export_dir(fake, exp, tmp_path / "redacted", "--redact") == 0
    files = read_dir(tmp_path / "redacted")
    assert not any(PLANTED.encode() in data for data in files.values())
    assert b"[REDACTED]" in files[f"runs/{run_ids[0]}/events.jsonl"]
    assert any(b"token=[REDACTED]" in data for p, data in files.items() if "/artifacts/" in p)
    readme = files["README.md"].decode()
    assert "Redaction" in readme and f"runs/{run_ids[0]}/events.jsonl" in readme
    assert exp_export.verify_checksums(files) == []
    assert read_tar(fake.client.experiment_export(exp, redact=True)) == files


def test_export_profiles_keep_the_credential_reference_only(finished, monkeypatch):
    fake, exp = finished  # noqa: F811
    monkeypatch.setenv("MAEF_FAKE_API_KEY", "value-that-must-not-appear")
    files = read_tar(fake.client.experiment_export(exp))
    profiles = {p: d for p, d in files.items() if p.startswith("profiles/models/")}
    assert profiles
    for data in profiles.values():
        assert yaml.safe_load(data)["credential_ref"].startswith(("env:", "none:", "aws:"))


def test_export_refuses_an_experiment_that_never_ran_and_a_running_one(fake, tmp_path):  # noqa: F811
    record = fake.client.experiment_create(fake.spec_path.read_text())
    with pytest.raises(MaefClientError) as caught:
        fake.client.experiment_export(record["id"])
    assert caught.value.status == 409 and caught.value.code == "experiment_not_run"
    assert export_dir(fake, record["id"], tmp_path / "none") == 2
    assert export_dir(fake, "missing", tmp_path / "missing") == 1


def test_export_a_stopped_experiment_works_and_a_running_one_needs_the_flag(fake, tmp_path):  # noqa: F811
    ticks = iter(range(0, 10_000, 10))
    code, _out, _err = fake.run(timeout=25, sleep=lambda s: None, clock=lambda: next(ticks))
    assert code == 3
    exp = fake.only_experiment()
    assert export_dir(fake, exp, tmp_path / "stopped") == 0
    assert json.loads((tmp_path / "stopped" / "experiment.json").read_text())["status"] == "stopped"
    fake.api.ledger.set_experiment_status(exp, "running")
    assert export_dir(fake, exp, tmp_path / "running") == 2
    assert export_dir(fake, exp, tmp_path / "running", "--allow-running") == 0


def test_export_refuses_a_nonempty_folder(finished, tmp_path):
    fake, exp = finished  # noqa: F811
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "x").write_text("x")
    assert export_dir(fake, exp, tmp_path / "full") == 2
