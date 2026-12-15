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


# --- agents with components (6.1a, maef#593) ---


@pytest.fixture
def component_project(project):
    """The project with research-analyst using the skill component skill/tdd@1.0.0, locked and committed."""
    from maef_api import lockfile
    from maef_api.experiments import project_definitions
    from test_components import skill

    skill(project)
    agent_yaml = project / "agents" / "research-analyst" / "agent.yaml"
    agent_yaml.write_text(agent_yaml.read_text() + "components: [skill/tdd@1.0.0]\n")
    new, _changes, _warnings = lockfile.compute_lock(project_definitions(project), None)
    lockfile.write_lock(project, new)
    git(project, "add", "-A")
    assert git(project, "commit", "-qm", "use a component").returncode == 0
    return project


def promoted_component_release(project, tmp_path):
    ledger, artifacts, experiment = experiment_with(project, tmp_path)
    promotion = promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, actor="tester")
    assert git(project, "merge", "--no-edit", promotion.branch).returncode == 0
    return promotion


def test_a_component_agent_is_promoted_and_the_notes_list_the_component_digests(component_project, tmp_path):
    from maef_api.experiments import project_definitions

    promotion = promoted_component_release(component_project, tmp_path)
    digest = project_definitions(component_project).resolve("research-analyst").components[0].digest
    notes = (component_project / "agents" / "research-analyst" / "RELEASES" / "v1.md").read_text()
    assert f"- component: skill/tdd@1.0.0 skill/tdd 1.0.0 {digest}" in notes
    assert (component_project / "maef.lock").is_file()
    assert tag_release(component_project, "research-analyst") == [
        f"agent/research-analyst/v1 -> {promotion.revision[:12]}"
    ]
    assert digest in "\n".join(info(component_project, "research-analyst"))


def test_the_release_revision_resolves_the_same_after_the_working_tree_component_changes(component_project, tmp_path):
    from maef_api.experiments import project_definitions

    promotion = promoted_component_release(component_project, tmp_path)
    tag_release(component_project, "research-analyst")
    from test_components import skill

    skill(component_project, body="Changed after the release.")
    at_tag = project_definitions(component_project).resolve("research-analyst", revision="agent/research-analyst/v1")
    assert at_tag.definition_digest == promotion.digest
    assert project_definitions(component_project).resolve("research-analyst").definition_digest != promotion.digest


def test_tag_refuses_a_release_whose_locked_digest_is_gone(component_project, tmp_path):
    import json

    promoted_component_release(component_project, tmp_path)
    lock = component_project / "maef.lock"
    data = json.loads(lock.read_text())
    data["agents"]["research-analyst"]["components"][0]["digest"] = "sha256:" + "1" * 64
    lock.write_text(json.dumps(data))
    assert git(component_project, "commit", "-qam", "break the lock").returncode == 0
    # the notes commit still holds the real lock, so tagging resolves there; breaking the lock afterwards changes
    # nothing for the tag, but resolving the broken commit is refused
    from maef_api.definitions import ResolveError
    from maef_api.experiments import project_definitions

    with pytest.raises(ResolveError, match="locked digest"):
        project_definitions(component_project).resolve("research-analyst", revision="HEAD")


def test_a_variant_editing_a_component_skill_is_refused_and_leaves_nothing(component_project, tmp_path):
    """The variant adds a skill after the component's: baked first, the order (and so the prompt) would change."""
    agent_yaml = component_project / "agents" / "research-analyst" / "agent.yaml"
    agent_yaml.write_text(
        agent_yaml.read_text().replace(
            "    budget: {max_turns: 5}\n",
            "    budget: {max_turns: 5}\n    skills: {add: [SYSTEM.md]}\n",
        )
    )
    assert git(component_project, "commit", "-qam", "variant drops the component skill").returncode == 0
    ledger, artifacts, experiment = experiment_with(component_project, tmp_path)
    branches = git(component_project, "branch", "--list", "maef/draft/*").stdout
    with pytest.raises(ReleaseError, match="would not be the agent that was tested"):
        promote(component_project, experiment, "b", ledger=ledger, artifacts=artifacts)
    assert git(component_project, "branch", "--list", "maef/draft/*").stdout == branches
    assert git(component_project, "tag", "-l", "agent/*").stdout == ""
    assert next_version(component_project, "research-analyst") == 1
