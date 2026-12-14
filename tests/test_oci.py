"""OCI registry, unit side (A.4, maef#477): references, deterministic layers, the manifest's shape, credential
config parsing, and the verified content-addressed cache. The live push/pull against Zot is test_oci_registry.py.
"""

import base64
import json
import tarfile

import pytest

from maef_api import oci
from maef_api.oci import (
    EMPTY_DIGEST,
    OciError,
    Reference,
    component_artifact,
    parse_reference,
    pull,
)
from test_components import mcp, skill

DIGEST = "sha256:" + "a" * 64


# --- references ---


def test_parse_reference_reads_tag_digest_and_oci_prefix():
    tagged = parse_reference("ghcr.io/acme/skills/tdd:1.2.0")
    assert (tagged.registry, tagged.repository, tagged.tag, tagged.digest) == (
        "ghcr.io",
        "acme/skills/tdd",
        "1.2.0",
        "",
    )
    assert str(tagged) == "ghcr.io/acme/skills/tdd:1.2.0"
    by_digest = parse_reference(f"oci://127.0.0.1:5000/repo@{DIGEST}")
    assert (by_digest.registry, by_digest.repository, by_digest.digest) == ("127.0.0.1:5000", "repo", DIGEST)
    assert str(by_digest) == f"127.0.0.1:5000/repo@{DIGEST}"


@pytest.mark.parametrize(
    "text", ["ghcr.io/acme/tdd", "no-registry/repo:1.0", "ghcr.io/acme/tdd@md5:1", "ghcr.io/acme/tdd:bad tag"]
)
def test_parse_reference_refuses_what_is_not_a_reference(text):
    with pytest.raises(OciError):
        parse_reference(text)


def test_a_reference_needs_exactly_one_of_tag_and_digest():
    with pytest.raises(OciError, match="exactly one"):
        Reference("ghcr.io", "acme/tdd", tag="1.0", digest=DIGEST)
    with pytest.raises(OciError, match="exactly one"):
        Reference("ghcr.io", "acme/tdd")


# --- layers ---


def test_tar_gzip_is_deterministic_and_round_trips(tmp_path):
    files = {"b.txt": b"two", "a/one.txt": b"one"}
    first = oci.tar_gzip(files)
    assert oci.tar_gzip(dict(reversed(list(files.items())))) == first  # insertion order is not an input
    oci.extract_tar_gzip(first, tmp_path / "out")
    assert (tmp_path / "out" / "b.txt").read_bytes() == b"two"
    assert (tmp_path / "out" / "a" / "one.txt").read_bytes() == b"one"


def test_tar_gzip_zeroes_mtime_and_ownership():
    data = oci.tar_gzip({"x.txt": b"x"})
    import io

    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        member = tar.getmembers()[0]
    assert (member.mtime, member.uid, member.gid, member.uname, member.gname) == (0, 0, 0, "", "")


# --- manifests ---


def test_a_skill_is_one_tree_layer_with_the_documented_annotations(tmp_path):
    folder = skill(tmp_path)
    artifact = component_artifact(folder, created="2026-01-02T03:04:05Z")
    manifest = json.loads(artifact.manifest())
    assert manifest["artifactType"] == "application/vnd.maef.skill.v1"
    assert manifest["config"] == {"mediaType": oci.EMPTY_MEDIA_TYPE, "digest": EMPTY_DIGEST, "size": 2}
    assert [layer["mediaType"] for layer in manifest["layers"]] == [oci.TREE_MEDIA_TYPE]
    annotations = manifest["annotations"]
    assert annotations["dev.maef.kind"] == "skill"
    assert annotations["dev.maef.digest"] == artifact.digest
    assert annotations["org.opencontainers.image.version"] == "1.0.0"
    assert annotations["org.opencontainers.image.title"] == "tdd"
    assert annotations["org.opencontainers.image.created"] == "2026-01-02T03:04:05Z"


def test_a_yaml_kind_is_one_titled_layer_per_file(tmp_path):
    folder = mcp(tmp_path)
    artifact = component_artifact(folder)
    manifest = json.loads(artifact.manifest())
    assert manifest["artifactType"] == "application/vnd.maef.mcp-server.v1"
    titled = {layer["annotations"]["org.opencontainers.image.title"]: layer for layer in manifest["layers"]}
    assert set(titled) == {"component.yaml", "mcp-server.yaml"}
    assert all(layer["mediaType"] == oci.YAML_MEDIA_TYPE for layer in titled.values())


def test_the_manifest_is_canonical_json(tmp_path):
    artifact = component_artifact(mcp(tmp_path))
    assert artifact.manifest() == oci.canonical_json(json.loads(artifact.manifest()))


# --- credentials ---


def test_credential_for_reads_the_docker_config(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"auths": {"ghcr.io": {"auth": base64.b64encode(b"me:secret").decode()}}}))
    credential = oci.credential_for("ghcr.io", files=[config])
    assert (credential.username, credential.password) == ("me", "secret")
    assert oci.credential_for("quay.io", files=[config]) is None


def test_credential_for_matches_a_key_with_a_scheme_and_path(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"auths": {"https://index.docker.io/v1/": {"identitytoken": "tok"}}}))
    assert oci.credential_for("index.docker.io", files=[config]).identity_token == "tok"


def test_credential_for_refuses_a_helper_instead_of_ignoring_it(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"credHelpers": {"ghcr.io": "secretservice"}}))
    with pytest.raises(OciError, match="helper"):
        oci.credential_for("ghcr.io", files=[config])


def test_a_credential_never_prints_its_secret():
    printed = repr(oci.Credential(username="me", password="hunter2"))
    assert "hunter2" not in printed


# --- the cache, and a pull that must refuse a wrong digest ---


def test_the_cache_is_content_addressed_and_checks_what_it_returns(tmp_path):
    digest = oci.cache_blob(tmp_path, b"hello")
    assert digest == oci.sha256_digest(b"hello")
    assert oci.cached_blob(tmp_path, digest) == b"hello"
    assert oci.cached_blob(tmp_path, DIGEST) is None
    (tmp_path / "blobs" / "sha256" / digest.removeprefix("sha256:")).write_bytes(b"tampered")
    with pytest.raises(OciError, match="corrupt"):
        oci.cached_blob(tmp_path, digest)
    with pytest.raises(OciError, match="corrupt"):
        oci.cache_blob(tmp_path, b"hello")


class FakeClient:
    """Just enough of RegistryClient for pull(): one manifest and its blobs."""

    def __init__(self, manifest: bytes, blobs: dict[str, bytes]):
        self._manifest, self._blobs = manifest, blobs

    def manifest(self, repository, reference):
        return self._manifest, oci.sha256_digest(self._manifest)

    def blob(self, repository, digest):
        return self._blobs[digest]


def test_pull_refuses_content_that_does_not_match_the_claimed_digest(tmp_path):
    artifact = component_artifact(skill(tmp_path / "src"))
    manifest = json.loads(artifact.manifest())
    manifest["annotations"]["dev.maef.digest"] = DIGEST
    blobs = {layer.digest: layer.data for layer in artifact.layers}
    with pytest.raises(OciError, match="refused"):
        pull(
            "127.0.0.1:1/maef/tdd:1.0.0",
            dest=tmp_path / "out",
            cache=tmp_path / "cache",
            client=FakeClient(oci.canonical_json(manifest), blobs),
        )
    assert not (tmp_path / "out" / "SKILL.md").exists()


def test_pull_refuses_a_tampered_layer(tmp_path):
    artifact = component_artifact(skill(tmp_path / "src"))
    manifest = artifact.manifest()
    blobs = {layer.digest: b"tampered" for layer in artifact.layers}
    with pytest.raises(OciError, match="does not match its digest"):
        pull(
            "127.0.0.1:1/maef/tdd:1.0.0",
            dest=tmp_path / "out",
            cache=tmp_path / "cache",
            client=FakeClient(manifest, blobs),
        )
