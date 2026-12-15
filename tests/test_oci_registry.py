"""OCI registry against a real Zot (A.4, maef#477): push, pull, the external oras check, immutability, and
push -> pull -> resolve -> run on the fake model.

Run with `make test-registry` (podman or docker starts a throwaway Zot, always removed). The plain `oras` CLI
checks, when installed, that what MAEF pushes is an ordinary OCI artifact; the rest needs only MAEF.
"""

import json
import os
import shutil
import subprocess
import time
import urllib.request

import pytest
import yaml

from conftest import TEST_CONTAINER_LABEL, TEST_PID_LABEL
from maef_api.oci import OciError, Reference, RegistryClient, pull, push_agent, push_component
from test_components import mcp, prompt, skill, write

ZOT_IMAGE = "ghcr.io/project-zot/zot-linux-amd64:latest"
RUNTIME = shutil.which("podman") or shutil.which("docker")
ORAS = shutil.which("oras")

pytestmark = [
    pytest.mark.registry,
    pytest.mark.skipif(RUNTIME is None, reason="registry: no podman or docker runtime"),
]


def _run(*args: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([RUNTIME, *args], capture_output=True, text=True, check=False, **kw)


def _ready(url: str, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310  http to the container we started
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.3)
    raise RuntimeError(f"{url} did not answer in {timeout}s")


@pytest.fixture(scope="module")
def zot(tmp_path_factory):
    """A throwaway Zot registry on a random localhost port, removed in a finally block whatever the tests do."""
    work = tmp_path_factory.mktemp("zot")
    (work / "data").mkdir()
    (work / "config.json").write_text(
        json.dumps(
            {
                "distSpecVersion": "1.1.0",
                "storage": {"rootDirectory": "/var/lib/registry"},
                "http": {"address": "0.0.0.0", "port": "5000"},
                "log": {"level": "error"},
            }
        )
    )
    name = f"maef-zot-test-{os.getpid()}"
    started = _run(
        "run",
        "-d",
        "--name",
        name,
        "--label",
        TEST_CONTAINER_LABEL,
        "--label",
        f"{TEST_PID_LABEL}={os.getpid()}",
        "-p",
        "127.0.0.1::5000",
        "-v",
        f"{work / 'data'}:/var/lib/registry:Z",
        "-v",
        f"{work / 'config.json'}:/etc/zot/config.json:Z",
        ZOT_IMAGE,
    )
    if started.returncode != 0:
        pytest.skip(f"registry: cannot start Zot (is the image pulled?): {started.stderr.strip()[:300]}")
    container = started.stdout.strip()
    try:
        mapped = _run("port", name, "5000")
        if mapped.returncode != 0 or not mapped.stdout.strip():
            pytest.skip(f"registry: Zot has no mapped port: {mapped.stderr.strip()[:300]}")
        host = f"127.0.0.1:{mapped.stdout.strip().rsplit(':', 1)[-1]}"
        _ready(f"http://{host}/v2/")
        yield host
    finally:
        _run("rm", "-f", *(["-t", "0"] if RUNTIME.endswith("podman") else []), container)


def test_a_component_round_trips_through_the_registry(zot, tmp_path):
    client = RegistryClient(zot)
    for folder, kind in ((skill(tmp_path), "skill"), (mcp(tmp_path), "mcp-server")):
        target = Reference(zot, f"maef-test/round-trip-{kind}", tag="1.0.0")
        pushed = push_component(folder, target, client=client, created="2026-01-02T03:04:05Z")
        dest = tmp_path / f"pulled-{kind}"
        pulled = pull(str(target), dest=dest, cache=tmp_path / "cache", client=client)
        assert (pulled.digest, pulled.manifest_digest) == (pushed.digest, pushed.manifest_digest)
        assert pulled.kind == kind
        source = {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
        assert {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob("*") if p.is_file()} == source
        assert (tmp_path / "cache" / "blobs" / "sha256").is_dir()  # the verified blobs are cached


def test_a_pulled_artifact_is_verified_from_the_cache_too(zot, tmp_path):
    client = RegistryClient(zot)
    target = Reference(zot, "maef-test/cache-check", tag="1.0.0")
    push_component(skill(tmp_path), target, client=client)
    cache = tmp_path / "cache"
    first = pull(str(target), dest=tmp_path / "one", cache=cache, client=client)
    second = pull(str(target), dest=tmp_path / "two", cache=cache, client=client)  # served from the cache
    assert first.digest == second.digest
    assert (tmp_path / "two" / "SKILL.md").is_file()


@pytest.mark.skipif(ORAS is None, reason="the oras CLI is not installed")
def test_the_plain_oras_cli_pulls_the_same_bytes(zot, tmp_path):
    target = Reference(zot, "maef-test/oras-check", tag="0.3.0")
    pushed = push_component(mcp(tmp_path), target, client=RegistryClient(zot))
    out = tmp_path / "oras-out"
    done = subprocess.run(
        [ORAS, "pull", "--plain-http", str(target), "-o", str(out)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    for path in (tmp_path / "mcp-servers" / "fetch").rglob("*"):
        if path.is_file():
            assert (out / path.name).read_bytes() == path.read_bytes()
    described = subprocess.run(
        [ORAS, "manifest", "fetch", "--plain-http", "--descriptor", str(target)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(described.stdout)["digest"] == pushed.manifest_digest


def test_a_version_tag_is_immutable(zot, tmp_path):
    client = RegistryClient(zot)
    target = Reference(zot, "maef-test/immutable", tag="1.0.0")
    first = push_component(skill(tmp_path / "one", body="One."), target, client=client)
    again = push_component(skill(tmp_path / "two", body="One."), target, client=client)
    assert not again.pushed and again.manifest_digest == first.manifest_digest
    with pytest.raises(OciError, match="immutable"):
        push_component(skill(tmp_path / "three", body="Three."), target, client=client)


@pytest.mark.skipif(ORAS is None, reason="the oras CLI is not installed")
def test_alias_moves_with_evidence_and_oras_discovers_it(zot, tmp_path, monkeypatch, capsys):
    from maef_api.aliases import read_alias
    from maef_api.artifacts import LocalArtifactStore
    from maef_api.cli import main
    from maef_api.ledger import Ledger
    from maef_api.oci import canonical_json
    from test_experiment_report import build_experiment

    project = tmp_path / "project"
    write(project / "maef.toml", "")
    (project / "runs").mkdir()
    monkeypatch.setenv("MAEF_HOME", str(project))
    for name in ("MAEF_DB", "MAEF_ARTIFACTS_DIR"):
        monkeypatch.delenv(name, raising=False)
    ledger = Ledger.open(project / "runs" / "maef.db")
    experiment = build_experiment(ledger, seeds=(1,), noises=(0,), repeats=1, splits=None)
    report = {
        "experiment_id": experiment,
        "status": "finished",
        "arms_order": ["a", "b"],
        "comparisons": [
            {
                "metric": "success",
                "arm": "b",
                "baseline": "a",
                "verdict": "better",
                "wording": "b vs a on success: better",
            }
        ],
    }
    stored = LocalArtifactStore(project / "artifacts").put(
        canonical_json(report), name="experiment-report.json", mime="application/json"
    )
    ledger.record_experiment_report(experiment, stored.digest, "json", {}, "sha256:" + "c" * 64)

    agent = tmp_path / "agent"
    write(
        agent / "agent.yaml",
        yaml.safe_dump(
            {
                "schema_version": "maef.dev/v1alpha1",
                "id": "demo",
                "version": "0.1.0",
                "display_name": "Demo",
                "description": "Aliased.",
            }
        ),
    )
    client = RegistryClient(zot)
    target = Reference(zot, "maef-test/aliased", tag="0.1.0")
    pushed = push_agent(agent, target, client=client)
    digest_ref = f"{target.registry}/{target.repository}@{pushed.manifest_digest}"
    assert read_alias(client, target.repository, "champion") == ""

    code = main(
        [
            "alias",
            "set",
            "demo",
            "champion",
            "--to",
            digest_ref,
            "--evidence",
            experiment,
            "--arm",
            "b",
            "--actor",
            "tester",
            "--plain-http",
        ]
    )
    assert code == 0, capsys.readouterr().err
    assert read_alias(client, target.repository, "champion") == pushed.manifest_digest

    discovered = subprocess.run(
        [ORAS, "discover", "--plain-http", digest_ref], capture_output=True, text=True, check=False
    )
    assert discovered.returncode == 0, discovered.stderr
    assert "application/vnd.maef.experiment-report.v1+json" in discovered.stdout
    assert "application/vnd.maef.alias-move.v1+json" in discovered.stdout

    assert main(["alias", "history", "demo", "champion"]) == 0
    printed = capsys.readouterr().out
    assert experiment in printed and pushed.manifest_digest in printed and "tester" in printed


def test_plan_apply_state_round_trip_on_zot(zot, tmp_path, monkeypatch, capsys):
    from maef_api.cli import main
    from maef_api.ledger import Ledger
    from maef_api.oci import RegistryClient
    from test_api import PROFILE
    from test_components import skill, write

    project = tmp_path / "project"
    write(project / "maef.toml", "")
    write(project / "model-profiles" / "local-default.yaml", PROFILE.format(id="local-default", extra=""))
    skill(project)
    agent_yaml = (
        "schema_version: maef.dev/v1alpha1\n"
        "id: demo\nversion: 0.1.0\ndisplay_name: Demo\ndescription: Plan probe.\n"
        "components: [skill/tdd@1.0.0]\n"
    )
    write(project / "agents" / "demo" / "agent.yaml", agent_yaml)
    (project / "runs").mkdir()
    Ledger.open(project / "runs" / "maef.db")
    monkeypatch.setenv("MAEF_HOME", str(project))
    repo = f"{zot}/maef-test/plan"
    first, second, third = (tmp_path / n for n in ("first.plan", "second.plan", "third.plan"))

    planned = main(["plan", "--repo", repo, "--plain-http", "-out", str(first), "--detailed-exitcode"])
    assert planned == 2, capsys.readouterr().err
    assert main(["apply", str(first), "--plain-http"]) == 0
    assert main(["plan", "--repo", repo, "--plain-http", "--detailed-exitcode"]) == 0  # the invariant: no changes

    capsys.readouterr()
    assert main(["state", "list"]) == 0
    listed = capsys.readouterr().out
    assert "agent/demo" in listed and repo in listed
    assert main(["state", "show", "component/skill/tdd"]) == 0
    assert "digest" in capsys.readouterr().out

    # a version that already exists with different content is refused
    write(project / "skills" / "tdd" / "SKILL.md", "---\nname: tdd\ndescription: Test first.\n---\nChanged.\n")
    assert main(["plan", "--repo", repo, "--plain-http", "--detailed-exitcode"]) == 1

    # bump the versions (a component change is a new agent build): a normal update, planned...
    write(project / "skills" / "tdd" / "component.yaml", "kind: skill\nname: tdd\nversion: 1.0.1\ndescription: TDD.\n")
    write(
        project / "agents" / "demo" / "agent.yaml",
        agent_yaml.replace("1.0.0", "1.0.1").replace("version: 0.1.0", "version: 0.2.0"),
    )
    assert main(["plan", "--repo", repo, "--plain-http", "-out", str(second), "--detailed-exitcode"]) == 2
    # ...then someone publishes that version before the apply: the plan is stale and refused
    push_component(project / "skills" / "tdd", f"{repo}/components/skill/tdd:1.0.1", client=RegistryClient(zot))
    assert main(["apply", str(second), "--plain-http"]) == 1
    # a fresh plan converges
    assert main(["plan", "--repo", repo, "--plain-http", "-out", str(third), "--detailed-exitcode"]) == 2
    assert main(["apply", str(third), "--plain-http"]) == 0
    assert main(["plan", "--repo", repo, "--plain-http", "--detailed-exitcode"]) == 0


def test_push_pull_resolve_and_run_on_the_fake_model(zot, tmp_path):
    from maef_api.adapters.base import ModelResponse
    from maef_api.definitions import Definitions
    from maef_api.harness import LedgerSink, PreparedRun, execute
    from maef_api.ledger import Ledger
    from maef_api.models import Budget
    from maef_api.registry import AgentRegistry, McpServerRegistry, ModelProfileRegistry, SandboxProfileRegistry
    from test_api import PROFILE
    from test_run_execution import FakeAdapter

    project = tmp_path / "project"
    write(project / "maef.toml", "")
    write(project / "model-profiles" / "local-default.yaml", PROFILE.format(id="local-default", extra=""))
    skill(project)
    prompt(project)
    write(
        project / "agents" / "demo" / "agent.yaml",
        yaml.safe_dump(
            {
                "schema_version": "maef.dev/v1alpha1",
                "id": "demo",
                "version": "0.1.0",
                "display_name": "Demo",
                "description": "A pulled agent.",
                "components": ["skill/tdd@1.0.0", "prompt/terse@1.0.0"],
            }
        ),
    )

    client = RegistryClient(zot)
    target = Reference(zot, "maef-test/agent-demo", tag="0.1.0")
    pushed = push_agent(project / "agents" / "demo", target, client=client, project=project)
    assert pushed.components and all(component.pushed for component in pushed.components)

    pulled_root = tmp_path / "pulled-project"
    write(pulled_root / "maef.toml", "")
    write(pulled_root / "model-profiles" / "local-default.yaml", PROFILE.format(id="local-default", extra=""))
    pulled = pull(str(target), project=pulled_root, cache=tmp_path / "cache", client=client)
    assert (pulled_root / "agents" / "demo" / "agent.yaml").is_file()
    assert (pulled_root / "components" / "skill" / "tdd" / "SKILL.md").is_file()
    assert len(pulled.components) == 2

    definitions = Definitions(
        AgentRegistry(pulled_root / "agents"),
        ModelProfileRegistry(pulled_root / "model-profiles"),
        SandboxProfileRegistry(pulled_root / "sandbox-profiles"),
        McpServerRegistry(pulled_root / "mcp-servers"),
        repo_root=pulled_root,
    )
    pinned = definitions.resolve("demo")
    store = Ledger(tmp_path / "run.db")
    store.ensure_account("default", 1_000_000)
    budget = Budget(max_tokens=100_000, max_turns=1)
    prompt_bytes = sum(len(data) for data in pinned.files.values()) + len("Question?")
    run_id = store.admit(pinned, budget, prompt_bytes=prompt_bytes, instruction="Question?", allow_dirty=True)
    run = PreparedRun(run_id, pinned, budget, store.get(run_id).reserved_tokens, "Question?")
    execute(LedgerSink(store, run_id), run, FakeAdapter(ModelResponse("ok", (), "end_turn", 10, 1)))
    detail = store.get(run_id)
    assert detail.status == "succeeded", detail.terminal_reason


COSIGN = shutil.which("cosign")


def keypair(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    done = subprocess.run(
        [COSIGN, "generate-key-pair"],
        cwd=keys,
        capture_output=True,
        text=True,
        env={**os.environ, "COSIGN_PASSWORD": ""},
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return keys / "cosign.key", keys / "cosign.pub"


@pytest.mark.skipif(COSIGN is None, reason="cosign is not installed")
def test_a_signed_artifact_verifies_and_tampering_fails(zot, tmp_path):
    from maef_api import signing
    from maef_api.oci import MANIFEST_MEDIA_TYPE, RegistryClient, component_artifact, sha256_digest
    from test_components import mcp, skill

    key, public = keypair(tmp_path)
    client = RegistryClient(zot)
    target = Reference(zot, "maef-test/signed", tag="1.0.0")
    pushed = push_component(skill(tmp_path / "s"), target, client=client)

    signing.sign(target, pushed.manifest_digest, key, password="")
    assert signing.verify(target, pushed.manifest_digest, public)[0]

    statement = signing.provenance(
        target,
        pushed.manifest_digest,
        source_commit="a" * 40,
        source_url="https://example.com/maef",
        builder_version="0.1.0",
        components=[{"kind": "component", "name": "skill/tdd", "digest": pushed.digest}],
        created="2026-01-01T00:00:00Z",
    )
    signing.attest(target, pushed.manifest_digest, statement, key)
    assert signing.verify_attestation(target, pushed.manifest_digest, public)[0]

    # tamper: the tag now points at other content, which the old signature does not cover
    other = component_artifact(mcp(tmp_path / "m"))
    for layer in other.layers:
        client.push_blob(target.repository, layer.data)
    client.push_blob(target.repository, b"{}")
    client.put_manifest(target.repository, target.tag, other.manifest(), MANIFEST_MEDIA_TYPE)
    assert not signing.verify(target, sha256_digest(other.manifest()), public)[0]


@pytest.mark.skipif(COSIGN is None, reason="cosign is not installed")
def test_the_policy_refuses_an_unsigned_pull(zot, tmp_path, monkeypatch):
    from maef_api import signing
    from maef_api.cli import main
    from maef_api.oci import RegistryClient
    from test_components import skill, write

    key, public = keypair(tmp_path)
    project = tmp_path / "project"
    write(project / "maef.toml", f'[registry]\nrequire_signed = true\ncosign_pub = "{public}"\n')
    target = Reference(zot, "maef-test/policy", tag="1.0.0")
    pushed = push_component(skill(tmp_path / "s"), target, client=RegistryClient(zot))
    monkeypatch.setenv("MAEF_HOME", str(project))
    assert main(["pull", str(target), "--plain-http"]) == 1  # unsigned: refused before anything is written
    assert not (project / "components").exists()
    signing.sign(target, pushed.manifest_digest, key, password="")
    assert main(["pull", str(target), "--plain-http"]) == 0
    assert (project / "components" / "skill" / "tdd" / "SKILL.md").is_file()
