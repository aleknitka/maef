"""Agent releases (6.1, maef#466): promote a winning arm into a draft, tag it after the merge, and info.

A temp git repository with the shipped agents and a model profile, and a real experiment built through the ledger.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from maef_api.artifacts import LocalArtifactStore
from maef_api.ledger import Ledger
from maef_api.release import ReleaseError, info, next_version, promote, tag_release
from test_api import PROFILE
from test_experiment_report import build_experiment

ROOT = Path(__file__).resolve().parents[1]


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("agents", "mcp-servers", "sandbox-profiles"):
        shutil.copytree(ROOT / name, root / name)
    (root / "maef.toml").write_text("")
    (root / "model-profiles").mkdir()
    (root / "model-profiles" / "local-default.yaml").write_text(PROFILE.format(id="local-default", extra=""))
    agent_yaml = root / "agents" / "research-analyst" / "agent.yaml"
    variant = "\nvariants:\n  tight:\n    description: A tighter budget.\n    budget: {max_turns: 5}\n"
    agent_yaml.write_text(agent_yaml.read_text() + variant)
    (root / ".gitignore").write_text("runs/\nartifacts/\n")
    assert git(root, "init", "-q").returncode == 0
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    git(root, "add", "-A")
    assert git(root, "commit", "-qm", "base").returncode == 0
    return root


def experiment_with(project, tmp_path, verdict="better"):
    ledger = Ledger.open(tmp_path / "ledger.db")
    experiment = build_experiment(ledger, seeds=(1,), noises=(0,), repeats=1, splits=None)
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    report = {
        "experiment_id": experiment,
        "status": "finished",
        "comparisons": [
            {
                "metric": "success",
                "arm": "b",
                "baseline": "a",
                "verdict": verdict,
                "wording": f"b vs a on success: {verdict}",
            }
        ],
    }
    stored = artifacts.put(json.dumps(report).encode(), name="report.json", mime="application/json")
    ledger.record_experiment_report(experiment, stored.digest, "json", {}, "sha256:" + "c" * 64)
    return ledger, artifacts, experiment


def test_promote_writes_a_draft_then_tag_then_info(project, tmp_path):
    ledger, artifacts, experiment = experiment_with(project, tmp_path)
    assert next_version(project, "research-analyst") == 1
    promotion = promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, actor="tester")
    assert (promotion.version, promotion.tag, promotion.verdict) == (1, "agent/research-analyst/v1", "better")
    draft = project / "runs" / "drafts" / promotion.draft_id
    notes = (draft / "agents" / "research-analyst" / "RELEASES" / "v1.md").read_text()
    assert promotion.digest in notes and experiment in notes and "b vs a on success: better" in notes
    assert (draft / "agents" / "research-analyst" / "agent.yaml").is_file()

    with pytest.raises(ReleaseError, match="merge"):
        tag_release(project, "research-analyst")

    merged = git(project, "merge", "--no-edit", promotion.branch)
    assert merged.returncode == 0, merged.stderr
    created = tag_release(project, "research-analyst")
    assert created == [f"agent/research-analyst/v1 -> {promotion.revision[:12]}"]
    tagged = "\n".join(info(project, "research-analyst"))
    assert "v1 tagged" in tagged and "= HEAD" in tagged and experiment in tagged


def test_a_within_noise_arm_is_refused_unless_forced_and_audited(project, tmp_path):
    ledger, artifacts, experiment = experiment_with(project, tmp_path, verdict="within_noise")
    with pytest.raises(ReleaseError, match="no clear win"):
        promote(project, experiment, "b", ledger=ledger, artifacts=artifacts)
    with pytest.raises(ReleaseError, match="--reason"):
        promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, force=True)
    promotion = promote(
        project, experiment, "b", ledger=ledger, artifacts=artifacts, force=True, reason="hotfix", actor="tester"
    )
    assert promotion.verdict == "within_noise"
    audited = [row for row in ledger.audit_after() if row["action"] == "agent.promote"]
    assert len(audited) == 1 and "forced=True" in audited[0]["outcome"] and "hotfix" in audited[0]["outcome"]


def test_an_unknown_arm_or_experiment_is_refused(project, tmp_path):
    ledger, artifacts, experiment = experiment_with(project, tmp_path)
    with pytest.raises(ReleaseError, match="unknown experiment"):
        promote(project, "nope-1", "b", ledger=ledger, artifacts=artifacts)
    with pytest.raises(ReleaseError, match="no arm"):
        promote(project, experiment, "zzz", ledger=ledger, artifacts=artifacts)


def test_info_before_any_release(project):
    shown = "\n".join(info(project, "research-analyst"))
    assert "released     none" in shown and "HEAD digest" in shown
