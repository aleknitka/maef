"""Specialist bundles (6.2, maef#470): bundle a released agent, install it into another project, run it.

Offline: temp folders, a temp git repository with a real release (as test_release makes one), and the fake model.
"""

import gzip
import hashlib
import io
import json
import shutil
import tarfile
import threading
from pathlib import Path

import pytest

from fake_model import make_server
from maef_api.adapters.openai_compatible import OpenAICompatibleAdapter
from maef_api.bundle import BundleError, install_bundle, make_bundle, secret_problems, verify_bundle
from maef_api.cli import main
from maef_api.credentials import Credentials
from maef_api.experiments import project_definitions
from maef_api.harness import LedgerSink, PreparedRun, execute
from maef_api.ledger import Ledger
from maef_api.models import Budget
from maef_api.release import promote, tag_release
from test_release import experiment_with, git, project  # noqa: F401  (the project fixture)

AGENT = "research-analyst"
PROFILE = """schema_version: maef.dev/v1alpha1
id: local-default
version: 0.1.0
display_name: Fake
vendor: Test
api_dialect: openai-compatible
endpoint: {{kind: openai-compatible, base_url: "{url}", model_id: fake}}
credential_ref: none:local
"""


@pytest.fixture
def released(project, tmp_path):  # noqa: F811
    """The project with research-analyst promoted, merged and tagged v1; returns (project, release digest)."""
    ledger, artifacts, experiment = experiment_with(project, tmp_path)
    promotion = promote(project, experiment, "b", ledger=ledger, artifacts=artifacts, actor="tester")
    assert git(project, "merge", "--no-edit", promotion.branch).returncode == 0
    tag_release(project, AGENT)
    return project, promotion.digest


def fresh_project(tmp_path, name="other", url="http://127.0.0.1:9/v1"):
    root = tmp_path / name
    (root / "model-profiles").mkdir(parents=True)
    (root / "maef.toml").write_text("")
    (root / "model-profiles" / "local-default.yaml").write_text(PROFILE.format(url=url))
    return root


def run_on_fake_model(root, tmp_path):
    """Run the project's agent against the fake model in-process; return the digest its run manifest records."""
    server = make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (root / "model-profiles" / "local-default.yaml").write_text(
            PROFILE.format(url=f"http://127.0.0.1:{server.server_address[1]}/v1")
        )
        pinned = project_definitions(root).resolve(AGENT)
        store = Ledger(tmp_path / "run.db")
        store.ensure_account("default", 5_000_000)
        budget = Budget(max_tokens=200_000, max_turns=6)
        run_id = store.admit(pinned, budget, prompt_bytes=100, instruction="What time is it?")
        run = PreparedRun(run_id, pinned, budget, store.get(run_id).reserved_tokens, "What time is it?", None)
        execute(LedgerSink(store, run_id), run, OpenAICompatibleAdapter(pinned.profile, Credentials({})))
        detail = store.get(run_id)
        assert detail.status == "succeeded"
        return next(e for e in detail.events if e.type == "run.manifest").payload["definition_digest"]
    finally:
        server.shutdown()
        server.server_close()


def layout_files(path: Path) -> dict[str, bytes]:
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def test_round_trip_bundle_install_run(released, tmp_path):
    root, digest = released
    out = tmp_path / "bundle"
    made = make_bundle(root, f"{AGENT}@v1", out)
    assert made.digest == "sha256:" + digest
    assert (out / "oci-layout").is_file() and (out / "index.json").is_file()
    index = json.loads((out / "index.json").read_text())
    assert [m["digest"] for m in index["manifests"]] and len(index["manifests"]) == 2
    for name, data in layout_files(out / "blobs" / "sha256").items():
        assert hashlib.sha256(data).hexdigest() == name  # content addressed
    target = fresh_project(tmp_path)
    installed = install_bundle(out, target)
    text = "\n".join(installed.lines())
    assert (
        f"agents/{AGENT}/agent.yaml" in text and "needs a model profile named local-default with tool calling" in text
    )
    assert "definition digest matches the release" in text
    assert "commit" in text  # a run refuses an agent folder with uncommitted changes
    git(target, "init", "-q")
    git(target, "add", "-A")
    assert git(target, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "install").returncode == 0
    assert run_on_fake_model(target, tmp_path).removeprefix("sha256:") == digest


def test_tar_form_round_trips_and_evidence_names_the_experiment(released, tmp_path):
    root, digest = released
    tar_path = tmp_path / "agent.tar"
    make_bundle(root, f"{AGENT}@v1", tar_path)
    verified = verify_bundle(tar_path)
    assert verified.digest == "sha256:" + digest and verified.evidence["experiment"]
    assert verified.evidence["definition_digest"] == "sha256:" + digest
    assert verified.requirements["capabilities"]["tool_calling"] is True
    assert "credential_ref" not in json.dumps(verified.requirements)
    target = fresh_project(tmp_path)
    install_bundle(tar_path, target)
    assert (target / "agents" / AGENT / "SYSTEM.md").is_file()
    assert (target / "mcp-servers").is_dir()


def test_a_tampered_blob_is_refused_and_nothing_is_written(released, tmp_path):
    root, _ = released
    out = tmp_path / "bundle"
    make_bundle(root, f"{AGENT}@v1", out)
    victim = next(p for p in sorted((out / "blobs" / "sha256").iterdir()) if p.stat().st_size > 100)
    data = bytearray(victim.read_bytes())
    data[len(data) // 2] ^= 1
    victim.write_bytes(bytes(data))
    target = fresh_project(tmp_path)
    before = layout_files(target)
    with pytest.raises(BundleError, match=f"checksum mismatch: blob sha256:{victim.name}"):
        install_bundle(out, target)
    assert layout_files(target) == before and not (target / "agents").exists()


def test_a_missing_blob_is_refused(released, tmp_path):
    root, _ = released
    out = tmp_path / "bundle"
    make_bundle(root, f"{AGENT}@v1", out)
    next(p for p in sorted((out / "blobs" / "sha256").iterdir()) if p.stat().st_size > 100).unlink()
    target = fresh_project(tmp_path)
    with pytest.raises(BundleError, match="missing"):
        install_bundle(out, target)
    assert not (target / "agents").exists()


def rewrite_tar(src: Path, dest: Path, extra=None, drop=()):
    with tarfile.open(src) as old, tarfile.open(dest, "w") as new:
        for member in old:
            if member.name not in drop:
                new.addfile(member, old.extractfile(member))
        for info, data in extra or []:
            new.addfile(info, io.BytesIO(data))


@pytest.mark.parametrize("bad", ["../escape", "/abs/path", "blobs/../../x"])
def test_a_tar_with_an_escaping_member_is_refused(released, tmp_path, bad):
    root, _ = released
    good = tmp_path / "good.tar"
    make_bundle(root, f"{AGENT}@v1", good)
    evil = tmp_path / "evil.tar"
    info = tarfile.TarInfo(bad)
    info.size = 1
    rewrite_tar(good, evil, extra=[(info, b"x")])
    target = fresh_project(tmp_path)
    with pytest.raises(BundleError, match="unsafe path"):
        install_bundle(evil, target)
    assert not (target / "agents").exists() and not (tmp_path / "escape").exists()


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE])
def test_a_tar_with_a_link_is_refused(released, tmp_path, kind):
    root, _ = released
    good = tmp_path / "good.tar"
    make_bundle(root, f"{AGENT}@v1", good)
    evil = tmp_path / "evil.tar"
    info = tarfile.TarInfo("blobs/sha256/" + "0" * 64)
    info.type, info.linkname = kind, "/etc/passwd"
    rewrite_tar(good, evil, extra=[(info, b"")])
    with pytest.raises(BundleError, match="symlink or hardlink"):
        install_bundle(evil, fresh_project(tmp_path))


def test_a_layout_with_a_symlink_or_stray_file_is_refused(released, tmp_path):
    root, _ = released
    out = tmp_path / "bundle"
    make_bundle(root, f"{AGENT}@v1", out)
    (out / "blobs" / "sha256" / ("1" * 64)).symlink_to("/etc/passwd")
    with pytest.raises(BundleError, match="symlink"):
        install_bundle(out, fresh_project(tmp_path))
    (out / "blobs" / "sha256" / ("1" * 64)).unlink()
    (out / "notes.txt").write_text("x")
    with pytest.raises(BundleError, match="not part of an OCI image layout"):
        install_bundle(out, fresh_project(tmp_path, "third"))


def test_the_bundle_holds_no_secrets(released, tmp_path, monkeypatch):
    root, _ = released
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-FAKE-bundle-test-key-0123456789")
    (root / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-FAKE-bundle-test-key-0123456789\n")
    (root / "model-profiles" / "local-default.yaml").write_text(
        (root / "model-profiles" / "local-default.yaml").read_text() + "# sk-ant-FAKE-bundle-test-key-0123456789\n"
    )
    out = tmp_path / "bundle"
    make_bundle(root, f"{AGENT}@v1", out)
    verified = verify_bundle(out)
    blobs = b"".join(verified.blobs.values())
    assert b"sk-ant-FAKE" not in blobs and b".env" not in blobs and b"ANTHROPIC_API_KEY" not in blobs
    for layer in verified.layers:  # and not inside the packed folders either
        if layer["mediaType"].endswith("tar+gzip"):
            raw = gzip.decompress(verified.blobs[layer["digest"]])
            assert b"sk-ant-FAKE" not in raw and b"ANTHROPIC_API_KEY" not in raw
    assert not any(
        "model-profiles" in (layer.get("annotations") or {}).get("dev.maef.bundle.path", "")
        for layer in verified.layers
    )


def test_a_released_secret_file_stops_the_bundle(released, tmp_path):
    root, _ = released
    folder = root / "agents" / AGENT
    (folder / ".env").write_text("TOKEN=abc\n")
    (folder / "deploy.key").write_text("not really\n")
    git(root, "add", "-A", "-f")
    git(root, "commit", "-qm", "oops, secrets")
    git(root, "tag", "-f", f"agent/{AGENT}/v1")
    with pytest.raises(BundleError, match=r"\.env: the file name looks like a secret"):
        make_bundle(root, f"{AGENT}@v1", tmp_path / "bundle")
    assert not (tmp_path / "bundle").exists()
    assert secret_problems({"a/b.pem": b"", "x.txt": b"-----BEGIN RSA PRIVATE KEY-----"}) == [
        "a/b.pem: the file name looks like a secret",
        "x.txt: the content looks like a secret (a key or token)",
    ]


def test_force_is_needed_to_overwrite_and_same_content_is_not_a_clash(released, tmp_path):
    root, _ = released
    out = tmp_path / "bundle"
    make_bundle(root, f"{AGENT}@v1", out)
    target = fresh_project(tmp_path)
    install_bundle(out, target)
    again = install_bundle(out, target)  # identical files: nothing to overwrite
    assert not again.written and again.unchanged
    prompt = target / "agents" / AGENT / "SYSTEM.md"
    prompt.write_text("changed locally\n")
    with pytest.raises(BundleError, match="--force"):
        install_bundle(out, target)
    assert prompt.read_text() == "changed locally\n"
    install_bundle(out, target, force=True)
    assert prompt.read_text() != "changed locally\n"


def test_cli_bundle_and_install(released, tmp_path, monkeypatch, capsys):
    root, _ = released
    monkeypatch.setenv("MAEF_HOME", str(root))
    out = tmp_path / "x.tar"
    assert main(["agent", "bundle", f"{AGENT}@v1", "-o", str(out)]) == 0
    target = fresh_project(tmp_path)
    assert main(["agent", "install", str(out), "--dir", str(target)]) == 0
    assert f"installed {AGENT}@v1" in capsys.readouterr().out
    assert main(["agent", "install", str(out), "--dir", str(target), "--force"]) == 0
    assert main(["agent", "bundle", f"{AGENT}@v7", "-o", str(tmp_path / "no")]) == 1
    assert "no release tag" in capsys.readouterr().err
    assert main(["agent", "bundle", f"{AGENT}@v1", "-o", str(out)]) == 1  # exists already
    shutil.rmtree(target)


def test_an_agent_with_a_component_installs_it_and_locks_it(project, tmp_path):  # noqa: F811
    from maef_api import lockfile
    from test_components import skill

    skill(project)
    agent_yaml = project / "agents" / AGENT / "agent.yaml"
    agent_yaml.write_text(agent_yaml.read_text() + "components: [skill/tdd@1.0.0]\n")
    digest = project_definitions(project).resolve(AGENT).definition_digest
    notes = project / "agents" / AGENT / "RELEASES" / "v1.md"
    notes.parent.mkdir()
    notes.write_text(
        f"# {AGENT} v1\n\n- definition digest: {digest}\n- evidence: experiment e-1, arm b (better),"
        f" arm digest {digest}\n"
    )
    git(project, "add", "-A")
    assert git(project, "commit", "-qm", "release with a component").returncode == 0
    git(project, "tag", f"agent/{AGENT}/v1")

    out = tmp_path / "bundle"
    made = make_bundle(project, f"{AGENT}@v1", out)
    assert made.components == ("skill/tdd@1.0.0",)
    target = fresh_project(tmp_path)
    installed = install_bundle(out, target)
    assert (target / "skills" / "tdd" / "SKILL.md").read_bytes() == (
        project / "skills" / "tdd" / "SKILL.md"
    ).read_bytes()
    assert "definition digest matches the release" in "\n".join(installed.lines())
    lock = lockfile.read_lock(target)
    assert lock is not None and lock.agents[AGENT].components[0].name == "tdd"
    assert lock.agents[AGENT].definition_digest == digest
