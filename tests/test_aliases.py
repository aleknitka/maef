"""Aliases with evidence (A.6, maef#480): the evidence check, alias names, and moves against a fake registry,
including what the ledger keeps. The Zot-backed alias tests are in test_oci_registry.py.
"""

import pytest

from maef_api import oci
from maef_api.aliases import AliasError, alias_tag, check_evidence, history, move, read_alias
from maef_api.ledger import Ledger
from maef_api.oci import Reference

DIGEST_A = "sha256:" + "a" * 64
TARGET_MANIFEST = oci.canonical_json({"schemaVersion": 2, "mediaType": oci.MANIFEST_MEDIA_TYPE, "layers": []})
TARGET_DIGEST = oci.sha256_digest(TARGET_MANIFEST)


def report(verdict: str = "better", status: str = "finished", arm: str = "b", baseline: str = "a") -> dict:
    return {
        "experiment_id": "exp-1",
        "status": status,
        "arms_order": [baseline, arm],
        "comparisons": [
            {
                "metric": "success",
                "arm": arm,
                "baseline": baseline,
                "verdict": verdict,
                "wording": f"{arm} vs {baseline} on success: {verdict}",
            }
        ],
    }


def test_evidence_needs_a_finished_experiment_with_a_win():
    assert check_evidence(report()) == (True, "better", "b vs a on success: better")
    assert check_evidence(report(), arm="b")[0]
    ok, verdict, _ = check_evidence(report(verdict="within_noise"))
    assert not ok and verdict == "within_noise"
    ok, verdict, _ = check_evidence(report(status="running"))
    assert not ok and verdict == "not_finished"
    ok, verdict, _ = check_evidence(report(verdict="worse"))
    assert not ok and verdict == "worse"
    assert not check_evidence(report(), arm="c")[0]  # no comparison for that arm


def test_alias_names():
    assert alias_tag("champion") == "alias.champion"
    for bad in ("", "bad name", "a/b"):
        with pytest.raises(AliasError):
            alias_tag(bad)


class FakeRegistry:
    """Just enough RegistryClient for the alias code: tags and blobs in memory."""

    def __init__(self) -> None:
        self.tags: dict[str, bytes] = {}
        self.blobs: set[str] = set()

    def manifest(self, repository, reference):
        if reference not in self.tags:
            raise oci.OciHTTPError(404, reference)
        data = self.tags[reference]
        return data, oci.sha256_digest(data)

    def push_blob(self, repository, data):
        self.blobs.add(oci.sha256_digest(data))
        return oci.sha256_digest(data)

    def put_manifest(self, repository, reference, data, media_type):
        self.tags[reference] = data
        return oci.sha256_digest(data)


def target() -> Reference:
    return Reference("127.0.0.1:1", "agents", tag="0.1.0")


def test_a_move_sets_the_alias_attaches_the_evidence_and_is_recorded(tmp_path):
    registry = FakeRegistry()
    registry.tags["0.1.0"] = TARGET_MANIFEST
    ledger = Ledger(tmp_path / "l.db")
    moved = move(
        agent="demo",
        alias="champion",
        target=target(),
        experiment_id="exp-1",
        report=report(),
        report_digest=DIGEST_A,
        client=registry,
        ledger=ledger,
        arm="b",
        actor="me",
    )
    assert (moved.from_digest, moved.to_digest, moved.verdict) == ("", TARGET_DIGEST, "better")
    assert registry.tags["alias.champion"] == TARGET_MANIFEST
    assert read_alias(registry, "agents", "champion") == TARGET_DIGEST
    assert len([tag for tag in registry.tags if tag.startswith("sha256-")]) == 2  # report + move referrers
    rows = history(ledger, "demo", "champion")
    assert len(rows) == 1
    assert (rows[0]["to_digest"], rows[0]["experiment_id"], rows[0]["actor"]) == (TARGET_DIGEST, "exp-1", "me")
    assert rows[0]["forced"] is False


def test_without_evidence_a_move_is_refused_unless_forced_with_a_reason(tmp_path):
    registry = FakeRegistry()
    registry.tags["0.1.0"] = TARGET_MANIFEST
    ledger = Ledger(tmp_path / "l.db")
    common = dict(
        agent="demo",
        alias="champion",
        target=target(),
        experiment_id="exp-1",
        report=report(verdict="within_noise"),
        report_digest=DIGEST_A,
        client=registry,
        ledger=ledger,
    )
    with pytest.raises(AliasError, match="needs evidence"):
        move(**common)
    with pytest.raises(AliasError, match="--reason"):
        move(**common, force=True)
    moved = move(**common, force=True, reason="hotfix")
    assert moved.forced
    assert history(ledger, "demo", "champion")[0]["reason"] == "hotfix"


def test_candidate_moves_freely_and_an_unset_alias_reads_empty(tmp_path):
    registry = FakeRegistry()
    registry.tags["0.1.0"] = TARGET_MANIFEST
    assert read_alias(registry, "agents", "champion") == ""
    moved = move(
        agent="demo",
        alias="candidate",
        target=target(),
        experiment_id="exp-1",
        report=report(verdict="within_noise"),
        report_digest=DIGEST_A,
        client=registry,
        ledger=Ledger(tmp_path / "l.db"),
    )
    assert moved.verdict == "free" and moved.to_digest == TARGET_DIGEST
