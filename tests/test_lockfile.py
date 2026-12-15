"""maef.lock (A.2, maef#476): resolve component references to exact digests, keep pins, upgrade, check, and refuse
runs that the lock does not cover."""

import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from maef_api import components as comp
from maef_api import lockfile
from maef_api.cli import main
from maef_api.definitions import PinnedDefinition, ResolveError
from maef_api.ledger import Ledger
from maef_api.manifest import build_conditions
from maef_api.models import RunRequest
from maef_api.runs import LockRefused, Runs
from test_components import defs, project, skill, write
from test_manifest import inputs

REF = "skill/tdd@^1.0.0"


def lock_text(root: Path) -> str:
    return (root / "maef.lock").read_text()


def lock_json(root: Path) -> dict:
    return json.loads(lock_text(root))


def run_lock(root: Path, monkeypatch, *args: str) -> int:
    monkeypatch.setenv("MAEF_HOME", str(root))
    return main(["lock", *args])


def runs_for(root: Path, tmp_path: Path, **kw) -> Runs:
    ledger = Ledger(tmp_path / "l.db")
    ledger.ensure_account("default", 5_000_000)
    return Runs(defs(root), ledger, execution_enabled=lambda: True, allow_dirty=lambda: True, **kw)


def request(agent_id: str = "demo", **kw) -> RunRequest:
    return RunRequest(agent_id=agent_id, instruction="go", **kw)


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    monkeypatch.delenv("MAEF_NO_LOCK", raising=False)


@pytest.fixture
def locked(tmp_path, monkeypatch):
    root = project(tmp_path, [REF])
    skill(root)
    assert run_lock(root, monkeypatch) == 0
    return root


def bump(root: Path, version: str, body: str = "Newer.") -> Path:
    """A second local version of the tdd skill, in its own folder (a skill folder is named like the skill)."""
    d = root / "components" / "skills" / "other" / "tdd"
    write(d / "component.yaml", f"kind: skill\nname: tdd\nversion: {version}\ndescription: The tdd component.\n")
    write(d / "SKILL.md", f"---\nname: tdd\ndescription: Test-first work.\n---\n{body}\n")
    return d


# --- the file ---


def test_lock_records_every_agent_and_variant_with_exact_identities(locked):
    data = lock_json(locked)
    assert data["version"] == 1
    assert sorted(data["agents"]) == ["demo", "demo@alt-prompt", "demo@cheap", "demo@only-a", "demo@skills-off"]
    entry = data["agents"]["demo"]
    [c] = entry["components"]
    digest = comp.load_component(locked / "skills" / "tdd").digest
    assert c == {
        "kind": "skill",
        "name": "tdd",
        "ref": REF,
        "version": "1.0.0",
        "digest": digest,
        "source": {"type": "local", "path": "skills/tdd", "oci": None},
    }
    assert entry["declaration"].startswith("sha256:")
    pinned = defs(locked).resolve("demo")
    assert entry["definition_digest"] == pinned.definition_digest
    assert entry["sandbox"]["profile"] == "restricted-local"
    # variants have their own declaration hash and definition digest
    assert data["agents"]["demo@cheap"]["declaration"] != entry["declaration"]
    assert data["agents"]["demo@cheap"]["definition_digest"] != entry["definition_digest"]


def test_lock_is_deterministic_and_a_second_lock_changes_nothing(locked, monkeypatch, capsys):
    first = lock_text(locked)
    assert first.endswith("}\n") and first.startswith('{\n  "agents"')
    assert run_lock(locked, monkeypatch) == 0
    assert lock_text(locked) == first
    assert "unchanged" in capsys.readouterr().err


def test_lock_records_the_sandbox_image_of_the_sandbox_profile(tmp_path, monkeypatch):
    root = project(tmp_path, [REF])
    skill(root)
    shutil.copy(Path(__file__).resolve().parents[1] / "sandbox-profiles" / "restricted-local.yaml", root / "x.yaml")
    (root / "sandbox-profiles").mkdir()
    (root / "x.yaml").rename(root / "sandbox-profiles" / "restricted-local.yaml")
    assert run_lock(root, monkeypatch) == 0
    sandbox = lock_json(root)["agents"]["demo"]["sandbox"]
    assert sandbox["profile"] == "restricted-local"
    assert sandbox["digest"].startswith("sha256:") and "@sha256:" in sandbox["image"]


def test_lock_agents_without_components_get_no_entry(tmp_path, monkeypatch):
    root = project(tmp_path)
    assert run_lock(root, monkeypatch) == 0
    assert lock_json(root) == {"agents": {}, "version": 1}


def test_lock_paths_are_project_relative_and_inside_the_project(tmp_path, monkeypatch, capsys):
    root = project(tmp_path, ["skills/tdd"])
    skill(root)
    assert run_lock(root, monkeypatch) == 0
    assert lock_json(root)["agents"]["demo"]["components"][0]["source"]["path"] == "skills/tdd"
    outside = skill(tmp_path / "outside")
    bad = project(tmp_path / "b", [str(outside)])
    assert run_lock(bad, monkeypatch) == 1
    assert "outside the project" in capsys.readouterr().err
    assert not (bad / "maef.lock").exists()


# --- re-resolving only what changed ---


def test_lock_keeps_a_pinned_version_when_a_newer_one_satisfies(locked, monkeypatch, capsys):
    before = lock_text(locked)
    bump(locked, "1.1.0")
    assert run_lock(locked, monkeypatch) == 0
    assert lock_text(locked) == before
    assert lock_json(locked)["agents"]["demo"]["components"][0]["version"] == "1.0.0"
    # and a run uses the locked version, not the newer one
    pinned = defs(locked).resolve("demo", pins=lockfile.pins_for(locked, defs(locked).agents.get_agent("demo"), None))
    assert pinned.components[0].version == "1.0.0"
    assert defs(locked).resolve("demo").components[0].version == "1.1.0"  # unlocked resolution moves
    capsys.readouterr()


def test_lock_upgrade_moves_all_and_prints_the_diff(locked, monkeypatch, capsys):
    old = lock_json(locked)["agents"]["demo"]["components"][0]
    new_dir = bump(locked, "1.1.0")
    capsys.readouterr()
    assert run_lock(locked, monkeypatch, "--upgrade") == 0
    out = capsys.readouterr().out
    new_digest = comp.load_component(new_dir).digest
    assert f"~ demo {REF}: 1.0.0 {old['digest'][:19]}... -> 1.1.0 {new_digest[:19]}..." in out
    assert lock_json(locked)["agents"]["demo"]["components"][0]["version"] == "1.1.0"
    assert lock_json(locked)["agents"]["demo"]["components"][0]["source"]["path"] == "components/skills/other/tdd"


def test_lock_upgrade_only_moves_the_named_references(tmp_path, monkeypatch, capsys):
    root = project(tmp_path, [REF, "prompt/terse@^1.0.0"])
    skill(root)
    from test_components import prompt

    prompt(root)
    assert run_lock(root, monkeypatch) == 0
    bump(root, "1.1.0")
    write(
        root / "components" / "prompts" / "terse2" / "component.yaml",
        "kind: prompt\nname: terse\nversion: 1.2.0\ndescription: d\n",
    )
    write(root / "components" / "prompts" / "terse2" / "prompt.md", "Shorter.\n")
    assert run_lock(root, monkeypatch, "--upgrade", "prompt/terse@^1.0.0") == 0
    versions = {c["name"]: c["version"] for c in lock_json(root)["agents"]["demo"]["components"]}
    assert versions == {"tdd": "1.0.0", "terse": "1.2.0"}
    assert run_lock(root, monkeypatch, "--upgrade", "skill/nope@1.0.0") == 1
    assert "not a declared component reference" in capsys.readouterr().err


def test_lock_relocks_a_reference_whose_locked_content_changed(locked, monkeypatch):
    write(locked / "skills" / "tdd" / "SKILL.md", "---\nname: tdd\ndescription: Test-first work.\n---\nedited\n")
    assert run_lock(locked, monkeypatch) == 0
    new = comp.load_component(locked / "skills" / "tdd").digest
    assert lock_json(locked)["agents"]["demo"]["components"][0]["digest"] == new


def test_lock_prunes_entries_that_are_no_longer_declared(locked, monkeypatch, capsys):
    agent = locked / "agents" / "demo" / "agent.yaml"
    agent.write_text(agent.read_text().replace(f"components:\n- {REF}\n", "").replace("variants:", "variants:"))
    assert "components" not in agent.read_text()
    capsys.readouterr()
    assert run_lock(locked, monkeypatch) == 0
    assert lock_json(locked)["agents"] == {}
    assert "- demo" in capsys.readouterr().out


# --- Q7: the old identity ---


def test_lock_records_the_first_definition_digest_and_keeps_it(locked, monkeypatch):
    first = lock_json(locked)["agents"]["demo"]["definition_digest"]
    write(locked / "skills" / "tdd" / "SKILL.md", "---\nname: tdd\ndescription: Test-first work.\n---\nedited\n")
    assert run_lock(locked, monkeypatch) == 0
    entry = lock_json(locked)["agents"]["demo"]
    assert entry["definition_digest"] == first
    assert defs(locked).resolve("demo").definition_digest != first


# --- --check ---


def test_lock_check_exits_0_when_current_and_1_when_stale_or_missing(tmp_path, monkeypatch, capsys):
    root = project(tmp_path, [REF])
    skill(root)
    assert run_lock(root, monkeypatch, "--check") == 1
    assert "maef.lock is missing" in capsys.readouterr().err
    assert run_lock(root, monkeypatch) == 0
    assert run_lock(root, monkeypatch, "--check") == 0
    before = lock_text(root)
    assert run_lock(root, monkeypatch, "--check") == 0 and lock_text(root) == before  # writes nothing
    write(root / "skills" / "tdd" / "SKILL.md", "---\nname: tdd\ndescription: Test-first work.\n---\nedited\n")
    capsys.readouterr()
    assert run_lock(root, monkeypatch, "--check") == 1
    err = capsys.readouterr().err
    assert "stale: demo" in err and "maef lock" in err
    assert run_lock(root, monkeypatch) == 0
    agent = root / "agents" / "demo" / "agent.yaml"
    agent.write_text(agent.read_text().replace("version: 0.1.0", "version: 0.2.0"))
    assert run_lock(root, monkeypatch, "--check") == 1
    assert "declaration changed" in capsys.readouterr().err


def test_lock_check_is_clean_without_a_lock_when_nothing_declares_components(tmp_path, monkeypatch):
    assert run_lock(project(tmp_path), monkeypatch, "--check") == 0


def test_lock_check_refuses_upgrade_together(locked, monkeypatch):
    assert run_lock(locked, monkeypatch, "--check", "--upgrade") == 2


# --- aliases ---


def test_lock_alias_references_parse_but_are_refused_until_a6(tmp_path, monkeypatch, capsys):
    assert comp.parse_ref("skill/tdd@champion") == ("skill", "tdd", "champion")
    with pytest.raises(comp.ComponentError, match=r"aliases arrive in A\.6 \(maef#480\)"):
        comp.resolve_ref("skill/tdd@champion", tmp_path)
    with pytest.raises(comp.ComponentError, match="bad version constraint"):
        comp.parse_ref("skill/tdd@>=1")  # still a plain syntax error
    root = project(tmp_path / "p", ["skill/tdd@champion"])
    skill(root)
    assert run_lock(root, monkeypatch) == 1
    assert "aliases arrive in A.6 (maef#480)" in capsys.readouterr().err
    with pytest.raises(ResolveError, match=r"aliases arrive in A\.6"):
        defs(root).resolve("demo")


# --- enforcement ---


def codes(runs: Runs, req: RunRequest) -> str:
    with pytest.raises(LockRefused) as exc:
        runs.submit(req)
    assert "maef lock" in str(exc.value)
    return exc.value.code


def test_lock_a_run_is_refused_without_a_lock(tmp_path):
    root = project(tmp_path, [REF])
    skill(root)
    assert codes(runs_for(root, tmp_path), request()) == "lock_missing"


def test_lock_a_locked_agent_and_variant_run(locked, tmp_path):
    runs = runs_for(locked, tmp_path)
    record = runs.submit(request())
    assert record.status == "admitted"
    assert runs.submit(request("demo@cheap")).status == "admitted"


def test_lock_a_run_uses_the_locked_version_not_a_newer_one(locked, tmp_path):
    bump(locked, "1.1.0")
    runs = runs_for(locked, tmp_path)
    runs.submit(request())
    [c] = (
        defs(locked)
        .resolve("demo", pins=lockfile.pins_for(locked, defs(locked).agents.get_agent("demo"), None))
        .components
    )
    assert c.version == "1.0.0"


def test_lock_an_agent_or_variant_absent_from_the_lock_is_refused(locked, tmp_path):
    lock = lock_json(locked)
    del lock["agents"]["demo@cheap"]
    (locked / "maef.lock").write_text(json.dumps(lock))
    runs = runs_for(locked, tmp_path)
    assert codes(runs, request("demo@cheap")) == "lock_missing"
    assert runs.submit(request()).status == "admitted"


def test_lock_a_changed_declaration_is_stale(locked, tmp_path):
    agent = locked / "agents" / "demo" / "agent.yaml"
    agent.write_text(agent.read_text().replace("version: 0.1.0", "version: 0.2.0"))
    assert codes(runs_for(locked, tmp_path), request()) == "lock_stale"


def test_lock_changed_component_content_is_stale(locked, tmp_path):
    write(locked / "skills" / "tdd" / "SKILL.md", "---\nname: tdd\ndescription: Test-first work.\n---\nedited\n")
    assert codes(runs_for(locked, tmp_path), request()) == "lock_stale"


def test_lock_an_unreadable_lock_is_stale(locked, tmp_path):
    (locked / "maef.lock").write_text("{not json")
    assert codes(runs_for(locked, tmp_path), request()) == "lock_stale"
    (locked / "maef.lock").write_text('{"version": 2, "agents": {}}')
    assert codes(runs_for(locked, tmp_path), request()) == "lock_stale"


def conditions(pinned: PinnedDefinition) -> dict:
    kw = inputs()
    built = build_conditions(
        kw["pinned"].model_copy(update={"unlocked": pinned.unlocked}),
        kw["budget"],
        kw["instruction"],
        kw["tools"],
        tool_servers=kw["tool_servers"],
        harness=kw["harness"],
        env=kw["env"],
    )
    return built.agent.model_dump(mode="json")


def test_lock_no_lock_runs_and_the_manifest_records_it(tmp_path):
    root = project(tmp_path, [REF])
    skill(root)
    runs = runs_for(root, tmp_path)
    assert runs.submit(request(no_lock=True)).status == "admitted"
    pinned = runs._pin(request(no_lock=True))
    assert pinned.unlocked is True and pinned.components[0].name == "tdd"
    assert conditions(pinned)["unlocked"] is True


def test_lock_env_override_allows_an_unlocked_run(tmp_path, monkeypatch):
    root = project(tmp_path, [REF])
    skill(root)
    monkeypatch.setenv("MAEF_NO_LOCK", "1")
    runs = runs_for(root, tmp_path)
    assert runs.submit(request()).status == "admitted"
    assert runs._pin(request()).unlocked is True


def test_lock_a_locked_run_is_not_marked_unlocked(locked, tmp_path):
    pinned = runs_for(locked, tmp_path)._pin(request())
    assert pinned.unlocked is False and "unlocked" not in conditions(pinned)


# --- regression: agents without components are unaffected ---


def test_lock_agents_without_components_need_no_lock_and_keep_their_digest(tmp_path):
    root = project(tmp_path)
    before = defs(root).resolve("demo").definition_digest
    runs = runs_for(root, tmp_path)
    assert runs.submit(request()).status == "admitted"
    assert runs.submit(request("demo@cheap")).status == "admitted"
    assert defs(root).resolve("demo").definition_digest == before
    assert not (root / "maef.lock").exists()
    assert "unlocked" not in conditions(runs._pin(request()))


def test_lock_http_refusal_is_409_with_a_code(tmp_path, monkeypatch):
    from maef_api import main as api

    root = project(tmp_path, [REF])
    skill(root)
    runs = runs_for(root, tmp_path)
    monkeypatch.setattr(api, "runs", runs)
    client = TestClient(api.app)
    res = client.post("/api/v1/runs", json={"agent_id": "demo", "instruction": "go"})
    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "lock_missing"
    assert "maef lock" in res.json()["detail"]["message"]
    res = client.post("/api/v1/runs", json={"agent_id": "demo", "instruction": "go", "no_lock": True})
    assert res.status_code == 202


def test_lock_experiment_create_is_refused_without_a_lock_unless_no_lock(tmp_path, monkeypatch):
    import copy
    from types import SimpleNamespace

    import yaml

    from maef_api.experiments import project_definitions
    from maef_api.experiments import service as experiments_service
    from test_experiment_spec import BASE, make_project

    root = make_project(tmp_path)
    agent = root / "agents" / "tdd-engineer" / "agent.yaml"
    data = yaml.safe_load(agent.read_text())
    data["components"] = [REF]
    agent.write_text(yaml.safe_dump(data, sort_keys=False))
    skill(root)
    ledger = Ledger(tmp_path / "e.db")
    ledger.ensure_account("default", 10_000_000)
    definitions = project_definitions(root)
    text = yaml.safe_dump(copy.deepcopy(BASE) | {"task": {"family": "bowling", "noise_levels": [0], "seeds": [1]}})

    def body(**kw):
        return SimpleNamespace(
            spec_yaml=text,
            git_rev=None,
            shuffle_seed=None,
            use_test_split=False,
            test_split_why=None,
            no_lock=False,
            **kw,
        )

    with pytest.raises(experiments_service.ExperimentError) as exc:
        experiments_service.create(ledger, definitions, body(), "tester")
    assert exc.value.status == 409 and exc.value.code == "lock_missing" and "maef lock" in exc.value.message
    assert experiments_service.create(
        ledger, definitions, SimpleNamespace(**{**vars(body()), "no_lock": True}), "tester"
    )
    assert run_lock(root, monkeypatch) == 0
    assert experiments_service.create(
        ledger,
        definitions,
        SimpleNamespace(**{**vars(body()), "spec_yaml": text.replace("skill-test", "skill-test-2")}),
        "tester",
    )
