"""Components (A.1, maef#475): the tree digest, the six kinds, references, immutability, resolving into a
definition, the manifest section, and that existing agents keep their definition digests."""

import hashlib
import json
import os
import random
import shutil
import tempfile
from pathlib import Path

import pytest
import yaml

from maef_api import components as comp
from maef_api.cli import main
from maef_api.definitions import Definitions, ResolveError, agent_problem, compute_definition_digest
from maef_api.manifest import AgentConditions, build_conditions, canonical_json
from maef_api.models import McpServerManifest
from maef_api.registry import AgentRegistry, McpServerRegistry, ModelProfileRegistry, SandboxProfileRegistry
from maef_api.schemas import check_schemas
from test_api import PROFILE
from test_manifest import inputs
from test_variants import BASE, write_agents

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/example/img@sha256:" + "a" * 64


def write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def meta(kind: str, name: str, version: str = "1.0.0") -> str:
    return yaml.safe_dump({"kind": kind, "name": name, "version": version, "description": f"The {name} component."})


def skill(root: Path, name: str = "tdd", version: str = "1.0.0", body: str = "Write the test first.") -> Path:
    d = root / "skills" / name
    write(d / MANIFEST, meta("skill", name, version))
    write(d / "SKILL.md", f"---\nname: {name}\ndescription: Test-first work.\n---\n{body}\n")
    return d


MANIFEST = "component.yaml"


def prompt(root: Path, name: str = "terse", version: str = "1.0.0", text: str = "Be brief.\n") -> Path:
    d = root / "prompts" / name
    write(d / MANIFEST, meta("prompt", name, version))
    write(d / "prompt.md", text)
    return d


def plugin(root: Path, name: str = "lint-kit", version: str = "1.0.0") -> Path:
    d = root / "plugins" / name
    write(d / MANIFEST, meta("plugin", name, version))
    write(d / ".claude-plugin" / "plugin.json", json.dumps({"name": name}))
    write(d / "commands" / "go.md", "go\n")
    return d


def mcp(root: Path, name: str = "fetch", version: str = "0.3.0") -> Path:
    d = root / "components" / "mcp" / name
    write(d / MANIFEST, meta("mcp-server", name, version))
    text = (ROOT / "mcp-servers" / "fetch.yaml").read_text()
    doc = yaml.safe_load(text)
    doc.update(id=name, version=version)
    write(d / "mcp-server.yaml", yaml.safe_dump(doc))
    return d


# --- the tree digest ---


def expected_digest(files: dict[str, bytes]) -> str:
    lines = b"".join(f"{p}\0{len(files[p])}\0{hashlib.sha256(files[p]).hexdigest()}\n".encode() for p in sorted(files))
    return "sha256:" + hashlib.sha256(lines).hexdigest()


def test_component_tree_digest_follows_the_documented_serialisation():
    files = {"b/z.txt": b"zed\n", "a.md": b"alpha\n", "b/a.bin": b"\xff\x00\x01"}
    assert comp.tree_digest(files) == expected_digest(files)


def test_component_tree_digest_normalises_line_endings_of_text_only():
    assert comp.tree_digest({"a.md": b"x\r\ny\r\n"}) == comp.tree_digest({"a.md": b"x\ny\n"})
    assert comp.tree_digest({"a.md": b"x\ry\n"}) != comp.tree_digest({"a.md": b"x\ny\n"})  # a lone CR stays
    binary = b"\x00a\r\nb"  # a NUL byte makes it binary: hashed raw
    assert comp.tree_digest({"a.bin": binary}) == expected_digest({"a.bin": binary})
    latin = b"caf\xe9\r\n"  # not UTF-8: binary
    assert comp.tree_digest({"a.txt": latin}) == expected_digest({"a.txt": latin})


def test_component_digest_ignores_creation_order_mtimes_and_modes(tmp_path):
    files = {f"d{i % 3}/f{i}.txt": f"content {i}\n".encode() for i in range(12)}
    files[MANIFEST] = meta("prompt", "x").encode()
    files["prompt.md"] = b"hi\n"
    digests = set()
    for n in range(3):
        d = tmp_path / f"copy{n}"
        order = list(files)
        random.Random(n).shuffle(order)  # noqa: S311  test data order
        for i, rel in enumerate(order):
            p = write(d / rel, files[rel])
            os.chmod(p, 0o600 if i % 2 else 0o755)
            os.utime(p, (1_000_000 * (n + 1) + i, 2_000_000 * (n + 1) + i))
        found, problems = comp.inspect_component(d)
        assert problems == [] and found is not None
        digests.add(found.digest)
    assert len(digests) == 1
    assert digests == {comp.tree_digest(files)}


def test_component_digest_changes_with_content_and_path(tmp_path):
    d = prompt(tmp_path)
    before = comp.load_component(d).digest
    write(d / "prompt.md", "Be brief!\n")
    assert comp.load_component(d).digest != before


def test_component_yaml_kinds_digest_the_canonical_json_of_the_validated_model(tmp_path):
    d = mcp(tmp_path)
    found = comp.load_component(d)
    model = McpServerManifest.model_validate(yaml.safe_load((d / "mcp-server.yaml").read_text()))
    assert found.digest == "sha256:" + hashlib.sha256(canonical_json(model.model_dump(mode="json"))).hexdigest()
    # Formatting and comments in the file do not matter, content does.
    write(d / "mcp-server.yaml", "# a comment\n" + (d / "mcp-server.yaml").read_text().replace("\n", "\n\n", 1))
    assert comp.load_component(d).digest == found.digest


# --- the kinds ---


def test_component_skill_lint_follows_agentskills(tmp_path):
    assert comp.inspect_component(skill(tmp_path))[1] == []
    for bad in ("Bad_Name", "double--hyphen", "-lead", "x" * 65):
        d = tmp_path / "skills" / bad
        write(d / MANIFEST, meta("skill", "tdd"))
        write(d / "SKILL.md", f"---\nname: {bad}\ndescription: d\n---\nbody\n")
        assert comp.inspect_component(d)[1], bad
    d = skill(tmp_path / "other", "tdd")
    shutil.move(d, tmp_path / "other" / "skills" / "renamed")  # directory name no longer matches
    problems = comp.inspect_component(tmp_path / "other" / "skills" / "renamed")[1]
    assert any("directory name" in p for p in problems)
    no_front = skill(tmp_path / "n", "tdd")
    write(no_front / "SKILL.md", "just text\n")
    assert any("frontmatter" in p for p in comp.inspect_component(no_front)[1])


def test_component_skill_with_crlf_is_valid(tmp_path):
    d = skill(tmp_path)
    write(d / "SKILL.md", "---\r\nname: tdd\r\ndescription: x\r\n---\r\nbody\r\n")
    assert comp.inspect_component(d)[1] == []


def test_component_plugin_needs_manifest_with_name(tmp_path):
    p = plugin(tmp_path)
    assert comp.inspect_component(p)[1] == []
    write(p / ".claude-plugin" / "plugin.json", "{}")
    assert any("name" in x for x in comp.inspect_component(p)[1])
    (p / ".claude-plugin" / "plugin.json").unlink()
    assert any("plugin.json is missing" in x for x in comp.inspect_component(p)[1])


def test_component_manifest_is_validated(tmp_path):
    d = write(tmp_path / "c" / MANIFEST, meta("prompt", "x", "1.0")).parent
    assert comp.inspect_component(d)[0] is None  # not semver
    d2 = write(tmp_path / "d" / MANIFEST, "kind: nonsense\n").parent
    assert comp.inspect_component(d2)[0] is None
    assert comp.inspect_component(tmp_path / "missing")[0] is None


def test_component_mcp_payload_id_must_match_name(tmp_path):
    d = mcp(tmp_path)
    doc = yaml.safe_load((d / "mcp-server.yaml").read_text())
    doc["id"] = "other"
    write(d / "mcp-server.yaml", yaml.safe_dump(doc))
    assert any("must equal the component name" in p for p in comp.inspect_component(d)[1])


def test_component_symlinks_and_big_files_are_refused(tmp_path, monkeypatch):
    d = prompt(tmp_path)
    outside = write(tmp_path / "secret.txt", "s")
    (d / "link").symlink_to(outside)
    assert any("symlink" in p for p in comp.inspect_component(d)[1])
    (d / "link").unlink()
    monkeypatch.setattr(comp, "MAX_FILE_BYTES", 10)
    assert any("too large" in p for p in comp.inspect_component(d)[1])


def test_component_schemas_match_the_models():
    assert check_schemas(ROOT / "schemas") == []
    for kind in comp.KINDS:
        assert (ROOT / "schemas" / f"component-{kind}.schema.json").is_file()
    assert (ROOT / "schemas" / "skill-frontmatter.schema.json").is_file()


def test_component_semver_constraints():
    s = comp.satisfies
    assert s("1.2.3", "1.2.3") and not s("1.2.4", "1.2.3")
    assert s("1.9.0", "^1.2.3") and not s("2.0.0", "^1.2.3") and not s("1.2.2", "^1.2.3")
    assert s("0.2.9", "^0.2.3") and not s("0.3.0", "^0.2.3")
    assert s("0.0.3", "^0.0.3") and not s("0.0.4", "^0.0.3")
    assert s("1.2.9", "~1.2.3") and not s("1.3.0", "~1.2.3")
    assert not s("1.3.0-rc.1", "^1.3.0")
    with pytest.raises(comp.ComponentError):
        comp.parse_ref("skill/tdd@>=1")
    assert comp.parse_ref("./skills/tdd") is None


# --- resolving ---


def project(tmp_path: Path, components=None, extra=None) -> Path:
    spec = dict(BASE, **({"components": components} if components else {}), **(extra or {}))
    root = tmp_path / "proj"
    write_agents(root / "agents", spec)
    (root / "model-profiles").mkdir()
    write(root / "model-profiles" / "local-default.yaml", PROFILE.format(id="local-default", extra=""))
    return root


def defs(root: Path) -> Definitions:
    return Definitions(
        AgentRegistry(root / "agents"),
        ModelProfileRegistry(root / "model-profiles"),
        SandboxProfileRegistry(root / "sandbox-profiles"),
        McpServerRegistry(root / "mcp-servers"),
    )


def test_component_agent_without_components_is_unchanged(tmp_path):
    root = project(tmp_path)
    pinned = defs(root).resolve("demo")
    assert pinned.components == []
    assert "components" not in pinned.agent.model_dump(mode="json", exclude_defaults=False)
    assert pinned.definition_digest == compute_definition_digest(pinned.definition_bytes, pinned.files)


def test_component_resolves_skill_by_version_digest_and_path(tmp_path):
    root = project(tmp_path)
    d = skill(root)
    digest = comp.load_component(d).digest
    for ref in ("skill/tdd@1.0.0", "skill/tdd@^1.0.0", "skill/tdd@~1.0.0", f"skill/tdd@{digest}", "skills/tdd"):
        root = project(tmp_path / ref.replace("/", "_").replace(":", "_"), [ref])
        skill(root)
        pinned = defs(root).resolve("demo")
        [rec] = pinned.components
        assert (rec.kind, rec.name, rec.version, rec.digest, rec.source) == ("skill", "tdd", "1.0.0", digest, ref)
        assert "components/skill/tdd/SKILL.md" in pinned.agent.skills
        assert pinned.files["components/skill/tdd/SKILL.md"].startswith(b"---")
        assert agent_problem(pinned) is None
        assert pinned.definition_digest == compute_definition_digest(
            pinned.definition_bytes, pinned.files, pinned.mcp_bytes
        )


def test_component_definition_digest_covers_component_content(tmp_path):
    root = project(tmp_path, ["skill/tdd@1.0.0"])
    d = skill(root)
    first = defs(root).resolve("demo").definition_digest
    write(d / "SKILL.md", "---\nname: tdd\ndescription: Test-first work.\n---\nchanged\n")
    assert defs(root).resolve("demo").definition_digest != first


def test_component_unknown_reference_is_refused(tmp_path):
    root = project(tmp_path, ["skill/nope@1.0.0"])
    with pytest.raises(ResolveError, match="no component"):
        defs(root).resolve("demo")
    root = project(tmp_path / "b", ["skill/tdd@2.0.0"])
    skill(root)
    with pytest.raises(ResolveError, match="no component"):
        defs(root).resolve("demo")
    root = project(tmp_path / "c", ["skill/tdd@sha256:" + "0" * 64])
    skill(root)
    with pytest.raises(ResolveError, match="no component"):
        defs(root).resolve("demo")


def test_component_same_version_with_different_content_is_refused(tmp_path):
    root = project(tmp_path, ["skill/tdd@1.0.0"])
    skill(root)
    other = skill(root / "components", "tdd", body="Different.")  # components/skills/tdd, same name and version
    with pytest.raises(ResolveError, match="immutable"):
        defs(root).resolve("demo")
    problems = comp.lint_project(root)
    assert any("immutable" in m for _p, m in problems)
    assert main(["component", "lint", str(other), "--root", str(root)]) == 1


def test_component_path_reference_cannot_escape_the_project(tmp_path):
    outside = skill(tmp_path / "outside")
    for ref in ("../outside/skills/tdd", str(outside), "skills/../../outside/skills/tdd"):
        root = project(tmp_path / "p", [ref])
        with pytest.raises(ResolveError, match=r"outside|\.\."):
            defs(root).resolve("demo")
        shutil.rmtree(root)
    root = project(tmp_path / "q", ["skills/linked"])
    (root / "skills").mkdir(exist_ok=True)
    (root / "skills" / "linked").symlink_to(outside / "skills" / "tdd")
    with pytest.raises(ResolveError, match="symlink"):
        defs(root).resolve("demo")


def test_component_path_reference_must_not_shadow_a_different_content_of_the_same_version(tmp_path):
    root = project(tmp_path, ["tools/terse-copy"])
    prompt(root)
    prompt(root / "tools", text="Different.\n")
    shutil.move(root / "tools" / "prompts" / "terse", root / "tools" / "terse-copy")
    with pytest.raises(ResolveError, match="immutable"):
        defs(root).resolve("demo")


def test_component_prompt_replaces_instructions_and_plugin_is_pinned(tmp_path):
    root = project(tmp_path, ["prompt/terse@1.0.0", "plugin/lint-kit@1.0.0"])
    prompt(root)
    plugin(root)
    pinned = defs(root).resolve("demo")
    assert pinned.instructions == "Be brief.\n"
    assert pinned.agent.instructions == "components/prompt/terse/prompt.md"
    assert "components/plugin/lint-kit/.claude-plugin/plugin.json" in pinned.files
    assert [r.kind for r in pinned.components] == ["prompt", "plugin"]
    assert agent_problem(pinned) is None


def test_component_mcp_server_component_is_pinned_like_a_manifest(tmp_path):
    root = project(tmp_path, ["mcp-server/fetch@0.3.0"], {"permissions": {"network_open": True}})
    mcp(root)
    pinned = defs(root).resolve("demo")
    assert pinned.agent.mcp_servers == ["fetch@0.3.0"]
    assert [m.id for m in pinned.mcp_servers] == ["fetch"]
    assert "fetch" in pinned.mcp_bytes
    assert agent_problem(pinned) is None


def test_component_a_variant_can_edit_what_components_add(tmp_path):
    variants = {"plain": {"skills": {"remove": ["components/skill/tdd/SKILL.md"]}}}
    root = project(tmp_path, ["skill/tdd@1.0.0"], {"variants": variants})
    skill(root)
    pinned = defs(root).resolve("demo@plain")
    assert pinned.agent.skills == [s for s in pinned.agent.skills if "components/" not in s]
    assert agent_problem(pinned) is None


def test_component_tampered_components_are_caught_by_the_worker_check(tmp_path):
    root = project(tmp_path, ["skill/tdd@1.0.0"])
    skill(root)
    pinned = defs(root).resolve("demo")
    assert agent_problem(pinned.model_copy(update={"components": []})) == "agent_mismatch"


def _committed(tmp_path, lock=True):
    """A one-component project committed to git (with maef.lock unless `lock` is false)."""
    import subprocess

    from maef_api import lockfile

    root = project(tmp_path, ["skill/tdd@1.0.0"])
    skill(root)
    if lock:
        new, _c, _w = lockfile.compute_lock(defs(root), None)
        lockfile.write_lock(root, new)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], check=True
    )
    return root


def test_a_revision_with_components_resolves_from_the_commit_not_the_working_tree(tmp_path):
    root = _committed(tmp_path)
    at_head = defs(root).resolve("demo", revision="HEAD")
    assert [c.digest for c in at_head.components] == [c.digest for c in defs(root).resolve("demo").components]
    assert at_head.definition_digest == defs(root).resolve("demo").definition_digest
    assert at_head.dirty is False
    # the working-tree component changes (same version, new content): the revision still gives the committed one
    skill(root, body="Changed after the commit.")
    assert defs(root).resolve("demo", revision="HEAD").definition_digest == at_head.definition_digest
    assert defs(root).resolve("demo", revision="HEAD").files == at_head.files
    shutil.rmtree(root / "skills")
    assert defs(root).resolve("demo", revision="HEAD").definition_digest == at_head.definition_digest


def test_a_revision_without_a_lock_or_with_a_missing_locked_digest_is_refused(tmp_path):
    import subprocess

    unlocked = _committed(tmp_path / "a", lock=False)
    with pytest.raises(ResolveError, match=r"maef\.lock"):
        defs(unlocked).resolve("demo", revision="HEAD")
    root = _committed(tmp_path / "b")
    lock = root / "maef.lock"
    data = json.loads(lock.read_text())
    data["agents"]["demo"]["components"][0]["digest"] = "sha256:" + "1" * 64  # a digest no commit holds
    lock.write_text(json.dumps(data))
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "bad lock"], check=True
    )
    with pytest.raises(ResolveError, match="locked digest"):
        defs(root).resolve("demo", revision="HEAD")


# --- the manifest ---


def test_component_manifest_lists_components_and_omits_the_section_without_them(tmp_path):
    root = project(tmp_path, ["skill/tdd@1.0.0"])
    skill(root)
    pinned = defs(root).resolve("demo")
    kw = inputs()
    with_c = build_conditions(
        kw["pinned"].model_copy(update={"components": pinned.components}),
        kw["budget"],
        kw["instruction"],
        kw["tools"],
        tool_servers=kw["tool_servers"],
        harness=kw["harness"],
        env=kw["env"],
    )
    dumped = with_c.agent.model_dump(mode="json")["components"]
    assert dumped == [
        {
            "kind": "skill",
            "name": "tdd",
            "version": "1.0.0",
            "digest": pinned.components[0].digest,
            "source": "skill/tdd@1.0.0",
            "path": "skills/tdd",
        }
    ]
    without = AgentConditions.model_fields["components"]
    assert without.exclude_if is not None
    plain = build_conditions(
        kw["pinned"],
        kw["budget"],
        kw["instruction"],
        kw["tools"],
        tool_servers=kw["tool_servers"],
        harness=kw["harness"],
        env=kw["env"],
    )
    assert "components" not in plain.agent.model_dump(mode="json")


# --- existing agents keep their digests ---

BASELINE = {
    "tdd-engineer": "00b29003d524508f7b75586c21de6b07676fb811da74455b2fcabf457a6b92cf",
    "research-analyst": "45acebea6f1ad151568afc9ec85f2dc496496dd235284c601e4f65faa03b23e7",
    "python-smoke": "9aa4b741fbc2b4f4e1f0085be72e0a0ff0711a602a4c22e518120be03089ce19",
    "tdd-engineer@no-python-skill": "0aa15995a0d0a1ce3f100dc03d94465936a42df446f807122ee299f5cc0d9810",
}


@pytest.mark.parametrize("ref", sorted(BASELINE))
def test_component_existing_agents_keep_their_definition_digest(ref):
    with tempfile.TemporaryDirectory() as tmp:
        write(Path(tmp) / "local-default.yaml", PROFILE.format(id="local-default", extra=""))
        d = Definitions(
            AgentRegistry(ROOT / "agents"),
            ModelProfileRegistry(Path(tmp)),
            SandboxProfileRegistry(ROOT / "sandbox-profiles"),
            McpServerRegistry(ROOT / "mcp-servers"),
        )
        pinned = d.resolve(ref)
    assert pinned.definition_digest == BASELINE[ref]
    assert pinned.components == []


# --- the CLI ---


def test_component_cli_digest_and_lint(tmp_path, capsys):
    d = skill(tmp_path)
    assert main(["component", "digest", str(d)]) == 0
    assert capsys.readouterr().out.strip() == comp.load_component(d).digest
    assert main(["component", "lint", str(d), "--root", str(tmp_path)]) == 0
    write(d / "SKILL.md", "no frontmatter\n")
    assert main(["component", "lint", str(d), "--root", str(tmp_path)]) == 1
    assert main(["component", "digest", str(d)]) == 1
    assert main(["component", "digest", str(tmp_path / "nope")]) == 1


# --- plugins in the loop (2.9) ---


def rich_plugin(root: Path, name: str = "bundle") -> Path:
    d = plugin(root, name)
    write(d / "skills" / "extra" / "SKILL.md", "---\nname: extra\ndescription: Extra care.\n---\nDouble-check.\n")
    write(d / "prompts" / "hint.md", "Be careful.\n")
    write(d / "mcp-servers" / "fetch.yaml", (ROOT / "mcp-servers" / "fetch.yaml").read_bytes())
    write(d / "hooks" / "hooks.json", "{}")
    return d


def test_a_plugin_contributes_skills_mcp_servers_fragments_and_hooks(tmp_path):
    root = project(tmp_path, ["plugin/bundle@1.0.0"], extra={"permissions": {"network_open": True}})
    write(root / "mcp-servers" / "fetch.yaml", (ROOT / "mcp-servers" / "fetch.yaml").read_bytes())
    rich_plugin(root)
    pinned = defs(root).resolve("demo")
    assert "components/plugin/bundle/skills/extra/SKILL.md" in pinned.agent.skills
    assert "fetch@0.3.0" in pinned.agent.mcp_servers
    assert "fetch" in pinned.mcp_bytes
    [record] = pinned.components
    assert record.contributes == [
        "mcp:fetch@0.3.0",
        "prompt:components/plugin/bundle/prompts/hint.md",
        "skill:components/plugin/bundle/skills/extra/SKILL.md",
        "hooks",
    ]


def test_two_plugins_providing_the_same_skill_conflict(tmp_path):
    root = project(tmp_path, ["plugin/a@1.0.0", "plugin/b@1.0.0"])
    for name in ("a", "b"):
        d = plugin(root, name)
        write(d / "skills" / "shared" / "SKILL.md", f"---\nname: shared\ndescription: {name}.\n---\n{name}\n")
    with pytest.raises(ResolveError, match="two plugins"):
        defs(root).resolve("demo")


def test_a_plugin_cannot_bring_an_mcp_server_the_project_lacks(tmp_path):
    root = project(tmp_path, ["plugin/bundle@1.0.0"])
    rich_plugin(root)
    with pytest.raises(ResolveError, match="not in mcp-servers"):
        defs(root).resolve("demo")


def test_a_plugin_skill_disappears_when_a_variant_drops_the_plugin(tmp_path):
    root = project(tmp_path, ["plugin/bundle@1.0.0"], extra={"permissions": {"network_open": True}})
    write(root / "mcp-servers" / "fetch.yaml", (ROOT / "mcp-servers" / "fetch.yaml").read_bytes())
    rich_plugin(root)
    agent = root / "agents" / "demo" / "agent.yaml"
    text = agent.read_text() + "variants:\n  no-bundle:\n    components: {remove: [plugin/bundle@1.0.0]}\n"
    agent.write_text(text)
    with_plugin = defs(root).resolve("demo")
    without = defs(root).resolve("demo@no-bundle")
    diff = set(with_plugin.agent.skills) ^ set(without.agent.skills)
    assert diff == {"components/plugin/bundle/skills/extra/SKILL.md"}
    assert "fetch@0.3.0" in with_plugin.agent.mcp_servers and without.agent.mcp_servers == []


# --- importing a Claude Code plugin (2.9) ---


def claude_plugin(source: Path) -> Path:
    manifest = json.dumps({"name": "kit", "version": "0.1.0", "description": "Kit."})
    write(source / ".claude-plugin" / "plugin.json", manifest)
    write(source / "skills" / "extra" / "SKILL.md", "---\nname: extra\ndescription: Extra.\n---\nCheck.\n")
    write(source / "hooks" / "hooks.json", "{}")
    write(source / "commands" / "x.md", "do it")
    write(source / ".mcp.json", json.dumps({"mcpServers": {"fetch": {"command": "uvx", "args": ["fetch"]}}}))
    return source


def test_plugin_import_converts_the_folder_and_lists_the_rest(tmp_path):
    root = project(tmp_path)
    write(root / "mcp-servers" / "fetch.yaml", (ROOT / "mcp-servers" / "fetch.yaml").read_bytes())
    result = comp.import_plugin(claude_plugin(tmp_path / "source"), root, maps={"fetch": "fetch@0.3.0"})
    dest = root / "plugins" / "kit"
    assert (dest / "component.yaml").is_file() and (dest / ".claude-plugin" / "plugin.json").is_file()
    assert (dest / "mcp-servers" / "fetch.yaml").read_bytes() == (root / "mcp-servers" / "fetch.yaml").read_bytes()
    assert "skills/extra/SKILL.md" in result.converted
    assert ".mcp.json fetch -> fetch@0.3.0" in result.converted
    assert any(line.startswith("hooks/") for line in result.not_converted)
    assert any(line.startswith("commands/") for line in result.not_converted)
    # the imported folder is a valid plugin component
    assert comp.load_component(dest).kind == "plugin"
    with pytest.raises(comp.ComponentError, match="already exists"):
        comp.import_plugin(claude_plugin(tmp_path / "again"), root)


def test_plugin_import_lists_unmapped_mcp_servers_and_dry_run_writes_nothing(tmp_path):
    root = project(tmp_path)
    source = claude_plugin(tmp_path / "source")
    result = comp.import_plugin(source, root, dry_run=True)
    assert result.dest is None and not (root / "plugins").exists()
    assert any("--map fetch=" in line for line in result.not_converted)


def test_plugin_import_refuses_a_non_semver_version(tmp_path):
    root = project(tmp_path)
    source = claude_plugin(tmp_path / "source")
    write(source / ".claude-plugin" / "plugin.json", json.dumps({"name": "kit", "version": "2026.12"}))
    with pytest.raises(comp.ComponentError, match="semantic version"):
        comp.import_plugin(source, root)


def test_plugin_prompt_fragments_are_appended_in_declared_order(tmp_path):
    root = project(tmp_path, ["plugin/b@1.0.0", "plugin/a@1.0.0"], extra={"permissions": {"network_open": True}})
    write(root / "mcp-servers" / "fetch.yaml", (ROOT / "mcp-servers" / "fetch.yaml").read_bytes())
    for name in ("a", "b"):
        d = plugin(root, name)
        write(d / "prompts" / "one.md", f"From {name} one.\n")
        write(d / "prompts" / "two.md", f"From {name} two.\n")
    pinned = defs(root).resolve("demo")
    prompt = pinned.system_prompt()
    assert prompt.startswith(pinned.instructions)  # a fragment never replaces the agent's instructions
    assert prompt.index("## From plugin b") < prompt.index("## From plugin a")  # declared order
    assert prompt.index("From b one.") < prompt.index("From b two.")  # file-name order within a plugin
