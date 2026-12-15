"""Agent variants (`agent@variant`): merge rules, the envelope, digests, API, ledger, manifest, lint."""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from maef_api import main
from maef_api.channel import LocalChannel
from maef_api.client import MaefClient, MaefClientError
from maef_api.definitions import Definitions, VariantRefused, compute_definition_digest
from maef_api.ledger import Ledger
from maef_api.lint import lint_repo
from maef_api.models import AgentDefinition, Budget
from maef_api.registry import AgentRegistry, ModelProfileRegistry, SandboxProfileRegistry
from maef_api.runs import Runs
from maef_api.variants import VariantError, apply_variant, split_ref
from maef_api.worker import Worker
from test_api import PROFILE
from test_run_execution import definition

ROOT = Path(__file__).resolve().parents[1]

BASE = {
    "schema_version": "maef.dev/v1alpha1",
    "id": "demo",
    "version": "0.1.0",
    "display_name": "Demo",
    "description": "d",
    "instructions": "SYSTEM.md",
    "skills": ["skills/a.md", "skills/b.md"],
    "tools": ["current_time", "read_agent_file"],
    "mcp_servers": [],
    "permissions": {"network_open": False},
    "runtime": {"model_profile": "local-default", "sandbox_profile": "restricted-local"},
    "budget": {"max_tokens": 100000, "max_duration_seconds": 600, "max_turns": 20},
    "variants": {
        "skills-off": {"skills": []},
        "only-a": {"skills": {"remove": ["skills/b.md"]}},
        "cheap": {"budget": {"max_tokens": 50000}},
        "alt-prompt": {"instructions": "ALT.md"},
    },
}


def agent(**changes) -> AgentDefinition:
    return AgentDefinition.model_validate({**BASE, **changes})


def with_variant(name, overlay, **base) -> AgentDefinition:
    return agent(variants={name: overlay}, **base)


def write_agents(root: Path, spec: dict | None = None) -> Path:
    directory = root / "demo"
    (directory / "skills").mkdir(parents=True)
    for rel in ("SYSTEM.md", "ALT.md", "skills/a.md", "skills/b.md"):
        (directory / rel).write_text(f"content of {rel}\n")
    (directory / "agent.yaml").write_text(yaml.safe_dump(spec or BASE, sort_keys=False))
    return root


@pytest.fixture
def env(tmp_path):
    agents = write_agents(tmp_path / "demo-agents")
    profiles = tmp_path / "demo-profiles"
    profiles.mkdir()
    (profiles / "local-default.yaml").write_text(PROFILE.format(id="local-default", extra=""))
    return SimpleNamespace(agents=agents, profiles=profiles, tmp=tmp_path)


def definitions(env, **kw) -> Definitions:
    return Definitions(AgentRegistry(env.agents), ModelProfileRegistry(env.profiles), **kw)


# --- merge rules ---


def test_an_unset_field_keeps_the_base_value():
    effective = apply_variant(agent(), "alt-prompt")
    assert effective.instructions == "ALT.md"
    assert effective.skills == ["skills/a.md", "skills/b.md"]
    assert effective.tools == ["current_time", "read_agent_file"]
    assert effective.budget == agent().budget and effective.runtime == agent().runtime
    assert effective.variants == {}


def test_no_variant_returns_the_agent_unchanged():
    base = agent()
    assert apply_variant(base, None) is base


def test_runtime_and_budget_merge_field_by_field():
    base = agent(
        variants={
            "x": {
                "runtime": {"sandbox_profile": "python-sandbox"},
                "budget": {"max_turns": 5},
                "permissions": {},
            }
        }
    )
    effective = apply_variant(base, "x")
    assert (effective.runtime.model_profile, effective.runtime.sandbox_profile) == ("local-default", "python-sandbox")
    assert effective.budget == Budget(max_tokens=100000, max_duration_seconds=600, max_turns=5)
    assert effective.permissions.network_open is False


def test_a_plain_list_replaces_the_base_list():
    assert apply_variant(agent(), "skills-off").skills == []
    effective = apply_variant(with_variant("x", {"skills": ["skills/b.md"]}), "x")
    assert effective.skills == ["skills/b.md"]


def test_add_and_remove_keep_order_and_never_duplicate():
    base = with_variant(
        "x", {"skills": {"remove": ["skills/a.md"], "add": ["skills/c.md", "skills/b.md", "skills/c.md"]}}
    )
    assert apply_variant(base, "x").skills == ["skills/b.md", "skills/c.md"]
    # add of a name already present is a no-op; the original position is kept
    base = with_variant("x", {"skills": {"add": ["skills/a.md", "skills/z.md"]}})
    assert apply_variant(base, "x").skills == ["skills/a.md", "skills/b.md", "skills/z.md"]


def test_removing_what_the_base_lacks_is_invalid():
    with pytest.raises(VariantError) as err:
        apply_variant(with_variant("x", {"skills": {"remove": ["skills/nope.md"]}}), "x")
    assert err.value.code == "invalid_variant"


def test_unknown_variant_lists_the_known_ones():
    with pytest.raises(VariantError) as err:
        apply_variant(agent(), "nope")
    assert err.value.code == "unknown_variant"
    assert err.value.known == ["alt-prompt", "cheap", "only-a", "skills-off"]
    assert "alt-prompt" in str(err.value)


# --- the envelope: narrowing is allowed, widening is refused ---


@pytest.mark.parametrize(
    "overlay, base",
    [
        ({"tools": ["current_time", "run_command"]}, {}),
        ({"tools": {"add": ["run_command"]}}, {}),
        ({"mcp_servers": ["fetch@0.3.0"]}, {}),
        ({"permissions": {"network_open": True}}, {}),
        ({"budget": {"max_tokens": 100001}}, {}),
        ({"budget": {"max_turns": 21}}, {}),
        ({"budget": {"max_duration_seconds": 601}}, {}),
    ],
)
def test_widening_the_base_is_refused(overlay, base):
    with pytest.raises(VariantError) as err:
        apply_variant(with_variant("x", overlay, **base), "x")
    assert err.value.code == "variant_widens"


def test_narrowing_the_base_is_allowed():
    base = agent(
        mcp_servers=["fetch@0.3.0"],
        permissions={"network_open": True},
        variants={
            "x": {
                "tools": {"remove": ["read_agent_file"]},
                "mcp_servers": [],
                "permissions": {"network_open": False},
                "budget": {"max_tokens": 1, "max_duration_seconds": 1, "max_turns": 1},
            }
        },
    )
    effective = apply_variant(base, "x")
    assert effective.tools == ["current_time"] and effective.mcp_servers == []
    assert effective.permissions.network_open is False
    assert effective.budget == Budget(max_tokens=1, max_duration_seconds=1, max_turns=1)


def test_a_variant_equal_to_the_base_is_not_widening():
    effective = apply_variant(
        with_variant("x", {"budget": {"max_tokens": 100000}, "tools": ["current_time", "read_agent_file"]}), "x"
    )
    assert effective.budget == agent().budget


# --- references ---


@pytest.mark.parametrize(
    "ref, expected",
    [("demo", ("demo", None)), ("demo@skills-off", ("demo", "skills-off")), ("a@b1", ("a", "b1"))],
)
def test_split_ref_valid(ref, expected):
    assert split_ref(ref) == expected


@pytest.mark.parametrize(
    "ref", ["demo@", "@x", "demo@X", "demo@a@b", "demo@-x", "demo@1x", "demo@a b", "demo@" + "a" * 64]
)
def test_split_ref_invalid(ref):
    with pytest.raises(VariantError) as err:
        split_ref(ref)
    assert err.value.code == "invalid_reference"


# --- digests ---


def test_each_variant_pins_to_its_own_digest_even_when_the_files_match(env):
    defs = definitions(env)
    base, cheap, only_a = defs.resolve("demo"), defs.resolve("demo@cheap"), defs.resolve("demo@only-a")
    other = defs.resolve("demo@skills-off")
    assert (
        len({base.definition_digest, cheap.definition_digest, only_a.definition_digest, other.definition_digest}) == 4
    )
    # `cheap` only changes the budget, so the pinned files are identical to the base's
    assert cheap.files == base.files
    assert (base.variant, cheap.variant) == (None, "cheap")
    assert cheap.agent.budget.max_tokens == 50000 and cheap.agent.variants == {}
    assert only_a.agent.skills == ["skills/a.md"] and set(only_a.files) == {"SYSTEM.md", "skills/a.md"}


def test_the_base_digest_is_what_it_was_before_variants(env):
    base = definitions(env).resolve("demo")
    assert base.definition_digest == compute_definition_digest(base.definition_bytes, base.files, base.mcp_bytes)
    assert compute_definition_digest(b"x", {}, None, "v") != compute_definition_digest(b"x", {})


def test_resolve_refuses_unknown_and_widening_variants(env):
    spec = {**BASE, "variants": {**BASE["variants"], "wide": {"tools": {"add": ["run_command"]}}}}
    write_agents_again = write_agents(env.tmp / "again", spec)
    defs = Definitions(AgentRegistry(write_agents_again), ModelProfileRegistry(env.profiles))
    with pytest.raises(VariantRefused) as err:
        defs.resolve("demo@nope")
    assert err.value.code == "unknown_variant" and "cheap" in err.value.known
    with pytest.raises(VariantRefused) as err:
        defs.resolve("demo@wide")
    assert err.value.code == "variant_widens"
    with pytest.raises(VariantRefused) as err:
        defs.resolve("demo@Bad")
    assert err.value.code == "invalid_reference"


def test_a_missing_variant_file_is_a_resolve_error(env):
    (env.agents / "demo" / "ALT.md").unlink()
    with pytest.raises(Exception, match=r"ALT\.md"):
        definitions(env).resolve("demo@alt-prompt")


# --- the git-revision path ---


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "agents").mkdir(parents=True)
    write_agents(root / "agents")
    shutil.copytree(ROOT / "sandbox-profiles", root / "sandbox-profiles")
    git(root, "init", "-q")
    git(root, "config", "user.name", "T")
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "commit.gpgsign", "false")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def repo_definitions(repo, profiles):
    return Definitions(
        AgentRegistry(repo / "agents"),
        ModelProfileRegistry(profiles),
        SandboxProfileRegistry(repo / "sandbox-profiles"),
        repo_root=repo,
    )


def test_a_variant_resolves_at_a_git_revision(repo, env):
    sha = git(repo, "rev-parse", "HEAD")
    defs = repo_definitions(repo, env.profiles)
    base = defs.resolve("demo", sha)
    only_a = defs.resolve("demo@only-a", sha)
    assert only_a.variant == "only-a" and only_a.git_rev == sha and not only_a.dirty
    assert only_a.agent.skills == ["skills/a.md"] and set(only_a.files) == {"SYSTEM.md", "skills/a.md"}
    assert only_a.definition_digest != base.definition_digest
    # the working-tree path pins the same bytes, so the digests agree
    assert defs.resolve("demo@only-a").definition_digest == only_a.definition_digest
    with pytest.raises(VariantRefused) as err:
        defs.resolve("demo@nope", sha)
    assert err.value.code == "unknown_variant"


# --- ledger and manifest ---


def test_the_variant_is_recorded_on_the_run_row(ledger_target, env):
    ledger = Ledger(ledger_target())
    ledger.ensure_account("default", 1_000_000)
    budget = Budget(max_tokens=500_000, max_turns=1)
    base = definition()
    with_variant_ = base.model_copy(update={"variant": "skills-off"})
    plain_id = ledger.admit(base, budget, prompt_bytes=10, instruction="Q?")
    variant_id = ledger.admit(with_variant_, budget, prompt_bytes=10, instruction="Q?")
    assert ledger.get(plain_id).variant is None
    detail = ledger.get(variant_id)
    assert detail.variant == "skills-off" and detail.agent_id == base.agent.id
    assert {r.id: r.variant for r in ledger.list()} == {plain_id: None, variant_id: "skills-off"}


# --- API ---


@pytest.fixture
def api(live_api, env, monkeypatch):
    """live_api, but with the real resolver over the demo agent instead of a canned pinned definition."""
    monkeypatch.setattr(
        main,
        "runs",
        Runs(definitions(env), live_api.ledger, execution_enabled=lambda: True, allow_dirty=lambda: True),
    )
    return live_api


def post(api, path, **body):
    status, _, data = api.transport.request("POST", path, json=body)
    return status, json.loads(data)


def test_preview_and_start_refuse_an_unknown_variant_with_the_known_list(api):
    for path in ("/api/v1/runs/preview", "/api/v1/runs"):
        status, body = post(api, path, agent_id="demo@nope", instruction="Hi")
        detail = body["detail"]
        assert status == 404 and detail["code"] == "unknown_variant"
        assert detail["known"] == ["alt-prompt", "cheap", "only-a", "skills-off"]
        assert "nope" in detail["message"]
    assert api.ledger.list() == []


def test_a_missing_agent_is_still_agent_not_found(api):
    status, body = post(api, "/api/v1/runs/preview", agent_id="ghost@cheap", instruction="Hi")
    assert status == 404 and body["detail"] == "Agent not found"


def test_a_malformed_reference_is_a_409(api):
    status, body = post(api, "/api/v1/runs/preview", agent_id="demo@Bad", instruction="Hi")
    assert status == 409 and body["detail"]["code"] == "invalid_reference"


def test_a_widening_variant_is_a_409_on_preview_and_start(api, env):
    spec = {**BASE, "variants": {"wide": {"budget": {"max_tokens": 200000}}}}
    (env.agents / "demo" / "agent.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))
    for path in ("/api/v1/runs/preview", "/api/v1/runs"):
        status, body = post(api, path, agent_id="demo@wide", instruction="Hi")
        assert status == 409 and body["detail"]["code"] == "variant_widens"
    assert api.ledger.list() == []


def test_preview_shows_the_variant_and_effective_values(api):
    status, body = post(api, "/api/v1/runs/preview", agent_id="demo@only-a", instruction="Hi")
    assert status == 200 and body["variant"] == "only-a" and body["agent_id"] == "demo"
    assert body["skills"] == ["skills/a.md"]
    status, body = post(
        api, "/api/v1/runs/preview", agent_id="demo@cheap", instruction="Hi", budget={"max_tokens": 80000}
    )
    assert body["effective_budget"]["max_tokens"] == 50000  # the variant's ceiling wins over a larger request
    status, body = post(api, "/api/v1/runs/preview", agent_id="demo", instruction="Hi")
    assert body["variant"] is None and body["skills"] == ["skills/a.md", "skills/b.md"]


def test_a_variant_run_carries_the_variant_on_the_record_and_in_the_manifest(api):
    client = MaefClient(api.transport)
    run_id = client.submit("demo@cheap", "Hello")["run_id"]
    base_id = client.submit("demo", "Hello")["run_id"]
    assert client.get_run(run_id)["variant"] == "cheap"
    assert client.get_run(run_id)["agent_id"] == "demo"
    assert client.get_run(base_id)["variant"] is None
    assert api.finish_queued() and api.finish_queued()
    assert client.get_run(run_id)["status"] == "succeeded"
    manifests = {}
    for rid in (run_id, base_id):
        ref = next(r for r in client.artifacts(rid) if r["name"] == "run-manifest.json")
        manifests[rid] = json.loads(client.download(ref["digest"]))
    conditions = manifests[run_id]["conditions"]["agent"]
    assert conditions["variant"] == "cheap" and conditions["id"] == "demo"
    assert manifests[base_id]["conditions"]["agent"]["variant"] is None
    assert manifests[run_id]["digest"] != manifests[base_id]["digest"]


def test_the_client_surfaces_an_unknown_variant_clearly(api):
    with pytest.raises(MaefClientError) as err:
        MaefClient(api.transport).submit("demo@nope", "Hello")
    assert err.value.status == 404 and err.value.code == "unknown_variant"
    assert "known: alt-prompt, cheap, only-a, skills-off" in err.value.message


def test_the_cli_exits_1_on_an_unknown_variant(api, capsys):
    from maef_api.cli import main as cli_main

    assert cli_main(["run", "demo@nope", "Hello"], client=MaefClient(api.transport)) == 1
    assert "unknown_variant" in capsys.readouterr().err


def test_a_run_whose_variant_changes_after_admission_is_rejected(env):
    ledger = Ledger(env.tmp / "w.db")
    ledger.ensure_account("default", 5_000_000)
    runs = Runs(definitions(env), ledger, execution_enabled=lambda: True, allow_dirty=lambda: True)
    from maef_api.models import RunRequest

    run_id = runs.submit(RunRequest(agent_id="demo@cheap", instruction="Hi")).id

    class Tampering(LocalChannel):
        def claim(self, worker_id):
            lease = super().claim(worker_id)
            pinned = lease.task.pinned.model_copy(update={"variant": "skills-off"})
            return lease.model_copy(update={"task": lease.task.model_copy(update={"pinned": pinned})})

    calls = []
    worker = Worker(Tampering(ledger), lambda profile: calls.append(profile), worker_id="w1")
    assert worker.run_once() is True
    detail = ledger.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("failed", "definition_mismatch")
    assert calls == []


# --- lint ---


@pytest.fixture
def lint_root(tmp_path):
    root = tmp_path / "lint"
    write_agents(root / "agents")
    shutil.copytree(ROOT / "sandbox-profiles", root / "sandbox-profiles")
    return root


def set_variants(root, variants):
    path = root / "agents" / "demo" / "agent.yaml"
    path.write_text(yaml.safe_dump({**BASE, "variants": variants}, sort_keys=False))


def messages(findings):
    return [(f.path, f.severity, f.message) for f in findings]


def test_lint_is_clean_for_valid_variants(lint_root):
    assert lint_repo(lint_root) == []


def test_lint_reports_a_variant_with_a_missing_skill_file(lint_root):
    set_variants(lint_root, {"x": {"skills": ["skills/gone.md"]}, "y": {"instructions": "GONE.md"}})
    found = messages(lint_repo(lint_root))
    assert (
        "agents/demo/agent.yaml",
        "error",
        "variants.x: file missing or outside the agent directory: skills/gone.md",
    ) in found
    assert (
        "agents/demo/agent.yaml",
        "error",
        "variants.y: file missing or outside the agent directory: GONE.md",
    ) in found


def test_lint_reports_a_widening_or_invalid_variant(lint_root):
    set_variants(
        lint_root,
        {"wide": {"tools": {"add": ["run_command"]}}, "bad": {"skills": {"remove": ["skills/zzz.md"]}}},
    )
    found = messages(lint_repo(lint_root))
    assert any(m.startswith("variants.wide: ") and "widens" in m for _, _, m in found)
    assert any(m.startswith("variants.bad: ") and "cannot remove" in m for _, _, m in found)


def test_lint_reports_an_unknown_sandbox_profile_in_a_variant(lint_root):
    set_variants(lint_root, {"x": {"runtime": {"sandbox_profile": "no-such-sandbox"}}})
    found = messages(lint_repo(lint_root))
    # no sandboxed tool in the base, so the same warning severity as the base agent would get
    assert ("agents/demo/agent.yaml", "warning", "variants.x: sandbox profile not found: no-such-sandbox") in found


def test_lint_does_not_repeat_what_the_base_already_reports(lint_root):
    (lint_root / "agents" / "demo" / "skills" / "a.md").unlink()
    set_variants(lint_root, {"x": {"instructions": "ALT.md"}})
    found = [m for _, _, m in messages(lint_repo(lint_root))]
    assert found == ["file missing or outside the agent directory: skills/a.md"]


def test_components_can_be_removed_but_not_added():
    """A plugin ablation is a variant that drops a component; a variant can never bring a new one."""
    base = agent(
        components=["plugin/lint-kit@1.0.0", "skill/tdd@1.0.0"],
        variants={"x": {"components": {"remove": ["plugin/lint-kit@1.0.0"]}}},
    )
    assert apply_variant(base, "x").components == ["skill/tdd@1.0.0"]
    # re-pinning an existing component is allowed: it is the same identity
    base = agent(
        components=["plugin/lint-kit@^1.0.0"],
        variants={"x": {"components": ["plugin/lint-kit@sha256:" + "a" * 64]}},
    )
    assert apply_variant(base, "x").components == ["plugin/lint-kit@sha256:" + "a" * 64]
    with pytest.raises(VariantError) as err:
        apply_variant(with_variant("x", {"components": {"add": ["plugin/evil@1.0.0"]}}), "x")
    assert err.value.code == "variant_widens"
