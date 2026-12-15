"""Signing and provenance (A.5, maef#479): cosign signatures and SLSA provenance as OCI referrers.

An enterprise registry must prove who published an agent and how it was built. Both records live beside
the artifact in the same OCI registry:
- a **cosign signature** of the artifact's manifest digest (`cosign sign`), key-based; keyless/Sigstore
  needs an interactive OIDC login, so it is an option, not the default;
- an **in-toto attestation** with a SLSA provenance predicate (`cosign attest --type slsaprovenance`):
  the source git commit, the builder (MAEF's version), and the input component digests.

The cosign CLI is driven as a process (like podman in sandbox.py): no Go library, no new dependency.
Signatures are attached to the manifest digest, so they cover the exact bytes a pull verifies.

A policy in `maef.toml` gates pulls:

    [registry]
    require_signed = true
    cosign_pub = "cosign.pub"   # the public key to verify with

Interface: `sign`, `verify`, `attest`, `verify_attestation`, `provenance`, `policy`, `require`.
"""

import json
import os
import shutil
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .oci import Reference, RegistryClient, parse_reference

POLICY_FILE = "maef.toml"
SLSA_PROVENANCE = "https://slsa.dev/provenance/v1"
STATEMENT_V1 = "https://in-toto.io/Statement/v1"
BUILDER_ID = "https://maef.dev/control-plane"


class SigningError(RuntimeError):
    """cosign is missing or failed, or a signature does not verify."""


def cosign_binary() -> str | None:
    return shutil.which("cosign")


def _run(
    args: list[str], *, env: dict[str, str] | None = None, stdin: str | None = None
) -> subprocess.CompletedProcess:
    binary = cosign_binary()
    if binary is None:
        raise SigningError("cosign is not installed (install it, or skip signing)")
    full_env = {**os.environ, **(env or {})}
    try:
        return subprocess.run(  # noqa: S603  fixed cosign argv, no shell
            [binary, *args],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=120,
            env=full_env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SigningError(f"cosign failed to run: {exc}") from None


def _insecure(reference: Reference) -> list[str]:
    """A plain-http registry (localhost, or one selected without TLS) needs cosign's opt-in."""
    local = reference.registry.split(":")[0] in ("localhost", "127.0.0.1", "::1")
    return ["--allow-insecure-registry"] if local else []


def _ref(reference: Reference, digest: str) -> str:
    return f"{reference.registry}/{reference.repository}@{digest}"


def sign(reference: Reference, digest: str, key: Path, *, password: str | None = None) -> None:
    """Sign the artifact's manifest digest. `password` is COSIGN_PASSWORD (empty for an unencrypted key).

    The signature is uploaded as an OCI referrer of the artifact; the transparency log is not used
    (`--tlog-upload=false`), so signing works without network beyond the registry itself."""
    done = _run(
        ["sign", "--key", str(key), *_insecure(reference), "--tlog-upload=false", "--yes", _ref(reference, digest)],
        env={"COSIGN_PASSWORD": os.environ.get("COSIGN_PASSWORD", "") if password is None else password},
    )
    if done.returncode != 0:
        raise SigningError(f"cosign sign failed: {done.stderr.strip()[:400]}")


def verify(reference: Reference, digest: str, public_key: Path) -> tuple[bool, str]:
    """(verified, cosign's message). Offline verification: no transparency log check."""
    done = _run(
        ["verify", "--key", str(public_key), *_insecure(reference), "--insecure-ignore-tlog", _ref(reference, digest)]
    )
    return done.returncode == 0, (done.stdout or done.stderr).strip()[:400]


def provenance(
    reference: Reference,
    digest: str,
    *,
    source_commit: str | None,
    source_url: str | None,
    builder_version: str,
    components: list[dict[str, str]],
    created: str,
) -> dict[str, Any]:
    """An in-toto Statement v1 with a SLSA provenance v1 predicate: who built what, from what."""
    return {
        "_type": STATEMENT_V1,
        "subject": [
            {
                "name": f"{reference.registry}/{reference.repository}",
                "digest": {"sha256": digest.replace("sha256:", "")},
            }
        ],
        "predicateType": SLSA_PROVENANCE,
        "predicate": {
            "buildDefinition": {
                "buildType": f"{BUILDER_ID}/oci-push/v1",
                "externalParameters": {
                    "registry": reference.registry,
                    "repository": reference.repository,
                    "reference": reference.reference,
                },
                "internalParameters": {"builder": BUILDER_ID, "maef_version": builder_version},
                "resolvedDependencies": [
                    {"name": f"{c.get('kind', '')}/{c.get('name', '')}", "digest": {"sha256": c.get("digest", "")}}
                    for c in components
                ],
            },
            "runDetails": {
                "builder": {"id": BUILDER_ID, "version": {"maef": builder_version}},
                "metadata": {
                    "invocationId": reference.reference,
                    "startedOn": created,
                    "finishedOn": created,
                    "source": {"commit": source_commit, "url": source_url},
                },
            },
        },
    }


def attest(reference: Reference, digest: str, statement: dict[str, Any], key: Path) -> None:
    """Attach the provenance to the artifact (cosign attest, SLSA v1 type).

    `statement` is the in-toto statement `provenance` returns; cosign wraps the predicate in its own
    statement (with the image's subject), so only `predicate` is passed on.
    """
    predicate = statement.get("predicate", statement)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(predicate, handle)
        path = handle.name
    try:
        done = _run(
            [
                "attest",
                "--key",
                str(key),
                "--type",
                "slsaprovenance1",
                "--predicate",
                path,
                *_insecure(reference),
                "--tlog-upload=false",
                "--yes",
                _ref(reference, digest),
            ],
            env={"COSIGN_PASSWORD": os.environ.get("COSIGN_PASSWORD", "")},
        )
    finally:
        Path(path).unlink(missing_ok=True)
    if done.returncode != 0:
        raise SigningError(f"cosign attest failed: {done.stderr.strip()[:400]}")


def verify_attestation(reference: Reference, digest: str, public_key: Path) -> tuple[bool, str]:
    done = _run(
        [
            "verify-attestation",
            "--key",
            str(public_key),
            "--type",
            "slsaprovenance1",
            *_insecure(reference),
            "--insecure-ignore-tlog",
            _ref(reference, digest),
        ]
    )
    return done.returncode == 0, (done.stdout or done.stderr).strip()[:400]


# --- the policy ---


@dataclass(frozen=True)
class Policy:
    """`[registry]` in maef.toml: require a signature before pulling, and the key to check it with."""

    require_signed: bool = False
    cosign_pub: str | None = None
    plain_http: bool = False


def policy(root: Path | str) -> Policy:
    path = Path(root) / POLICY_FILE
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Policy()
    section = data.get("registry") or {}
    if not isinstance(section, dict):
        return Policy()
    return Policy(
        require_signed=section.get("require_signed") is True,
        cosign_pub=section.get("cosign_pub"),
        plain_http=section.get("plain_http") is True,
    )


def require(reference: Reference, digest: str, root: Path | str) -> None:
    """Refuse (SigningError) when the policy requires a signature and this artifact has no valid one."""
    configured = policy(root)
    if not configured.require_signed:
        return
    if not configured.cosign_pub:
        raise SigningError("require_signed is set but [registry] cosign_pub is missing")
    ok, message = verify(reference, digest, Path(root) / configured.cosign_pub)
    if not ok:
        raise SigningError(f"{reference}: not signed by {configured.cosign_pub}: {message}")


def manifest_digest(client: RegistryClient, reference: Reference) -> str:
    """The digest a signature covers: the artifact manifest's."""
    _manifest, digest = client.manifest(reference.repository, reference.reference)
    return digest


def reference_of(text: str) -> Reference:
    return parse_reference(text)
