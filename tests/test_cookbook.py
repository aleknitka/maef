"""The cookbook examples (U.5, maef#523): every spec validates against a real project, and every README has the
sections a reader needs. The fake-model end-to-end run of the experiment machinery is tested in
test_experiment_cli.py; here the examples themselves are the subject.
"""

import shutil
from pathlib import Path

import pytest
import yaml

from maef_api.experiments import project_definitions
from maef_api.experiments.spec import validate_spec
from test_api import PROFILE

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = sorted((ROOT / "examples").glob("*/spec.yaml"))
SECTIONS = ("**Question:**", "**Setup:**", "**Command:**", "**Expected shape:**", "**How to read it:**", "**Cost:**")


def cook_project(tmp_path: Path) -> Path:
    """A project holding everything the examples reference: the shipped agents, a profile per model they name,
    the capitals task suite, and the extra instructions file of the prompt example."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "maef.toml").write_text("")
    for name in ("agents", "sandbox-profiles", "mcp-servers"):
        shutil.copytree(ROOT / name, root / name)
    (root / "model-profiles").mkdir()
    (root / "model-profiles" / "local-default.yaml").write_text(PROFILE.format(id="local-default", extra=""))
    for name in ("ollama", "lmstudio"):
        text = (ROOT / "examples" / "model-profiles" / f"{name}.yaml").read_text()
        start = text.index("id: ") + len("id: ")
        profile_id = text[start : text.index("\n", start)].strip()
        # A profile is found by its file name, which must be its id.
        (root / "model-profiles" / f"{profile_id}.yaml").write_text(text)
    shutil.copytree(ROOT / "examples" / "tasks" / "capitals", root / "tasks" / "capitals")
    shutil.copy(ROOT / "examples" / "prompt-ab" / "files" / "SYSTEM-strict.md", root / "agents" / "research-analyst")
    return root


@pytest.mark.parametrize("spec_path", EXAMPLES, ids=lambda p: p.parent.name)
def test_an_example_validates(spec_path, tmp_path):
    data = yaml.safe_load(spec_path.read_text())
    errors = validate_spec(data, project_definitions(cook_project(tmp_path)))
    assert errors == [], [str(e) for e in errors]


@pytest.mark.parametrize("spec_path", EXAMPLES, ids=lambda p: p.parent.name)
def test_an_example_readme_explains_it(spec_path):
    readme = spec_path.parent / "README.md"
    text = readme.read_text()
    for section in SECTIONS:
        assert section in text, f"{readme.name} has no {section}"
    assert yaml.safe_load(spec_path.read_text())["id"] == spec_path.parent.name


def test_the_cookbook_indexes_every_example():
    page = (ROOT / "docs" / "COOKBOOK.md").read_text()
    for spec_path in EXAMPLES:
        assert f"examples/{spec_path.parent.name}/README.md" in page  # relative or a GitHub URL


def test_an_example_runs_end_to_end_on_the_fake_model(live_api, tmp_path, monkeypatch):
    """The same in-process API + worker + fake model as test_experiment_cli, driving a shipped example."""
    import yaml as _yaml

    from maef_api import main
    from maef_api.runs import Runs
    from test_experiment_cli import Fake, make_project

    root = make_project(tmp_path)
    monkeypatch.setenv("MAEF_HOME", str(root))
    # The fake model never calls a tool, and a sandboxed tool would need a container runtime to start the run.
    agent = root / "agents" / "tdd-engineer" / "agent.yaml"
    data = _yaml.safe_load(agent.read_text())
    data["tools"] = ["read_agent_file"]
    agent.write_text(_yaml.safe_dump(data, sort_keys=False))
    # The server resolves arms through the project's real definitions, not live_api's pinned stand-in.
    monkeypatch.setattr(
        main,
        "runs",
        Runs(
            project_definitions(root),
            live_api.ledger,
            execution_enabled=main.execution_enabled,
            allow_dirty=main.allow_dirty,
        ),
    )
    fake = Fake(live_api, root, ROOT / "examples" / "skill-ablation" / "spec.yaml")
    code, out, err = fake.run()
    assert code == 0, err
    assert "experiment:" in out and "finished" in out
