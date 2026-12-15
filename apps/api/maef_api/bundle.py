"""Specialist bundles (6.2, maef#470): a released agent packaged so it runs on another install.

A bundle is an OCI image layout (docs/AGENTS_AS_CODE.md, section 7): a directory with `oci-layout`, `index.json` and
`blobs/sha256/<hex>`, or a `.tar` of that directory. Nothing is pushed to a registry; installing pulls by digest from
the layout. `maef agent bundle NAME@vN -o PATH` writes one from the release tag `agent/NAME/vN`; `maef agent install
PATH [--dir PROJECT] [--force]` verifies it and unpacks it.

The layout:
- `index.json` lists two manifests: the bundle manifest (artifactType `application/vnd.maef.bundle.v1`, annotation
  `org.opencontainers.image.ref.name` = `NAME@vN`) and the release evidence, a referrer whose `subject` is the
  bundle manifest.
- The bundle manifest's layers, each annotated with its role and project-relative path: the agent folder at the
  release revision (one tree tar+gzip), each component (a tree), each MCP server manifest and the sandbox profile
  (yaml), and `requirements.json` (what the model profile must provide).
- The evidence referrer holds `evidence.json`: the experiment, the report digest (when the ledger is there to say),
  the release revision and the definition digest.

What is left out, on purpose: model profiles (endpoints and credential references stay on the install that owns
them), sandbox images (the profile names them by reference; they are not packed), run data, and anything that looks
like a secret: the bundle is refused when a file's name or content matches (`secret_problems`).

Install checks every blob's sha256 against the digest that names it, and the chain index -> manifest -> layers
(sizes and digests), before it writes anything. Tar members and layout paths must be plain relative paths: no
absolute paths, no `..`, no symlinks or hardlinks, nothing outside the three layout entries.

Interface: `make_bundle`, `install_bundle`, `run_cli`; `BundleError`.
"""

import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .definitions import _ID_CHARS
from .gitrepo import GitError, GitRepo, run_git
from .manifest import canonical_json
from .oci import (
    ANNOTATION_TITLE,
    ANNOTATION_VERSION,
    EMPTY_CONFIG,
    EMPTY_DIGEST,
    EMPTY_MEDIA_TYPE,
    INDEX_MEDIA_TYPE,
    MAEF_DIGEST,
    MAEF_KIND,
    MANIFEST_MEDIA_TYPE,
    TREE_MEDIA_TYPE,
    YAML_MEDIA_TYPE,
    sha256_digest,
    tar_gzip,
)
from .project import ProjectNotFoundError

BUNDLE_TYPE = "application/vnd.maef.bundle.v1"
EVIDENCE_TYPE = "application/vnd.maef.release-evidence.v1"
REQUIREMENTS_MEDIA_TYPE = "application/vnd.maef.model-requirements.v1+json"
EVIDENCE_MEDIA_TYPE = "application/vnd.maef.release-evidence.v1+json"
ANNOTATION_REF_NAME = "org.opencontainers.image.ref.name"
ROLE = "dev.maef.bundle.role"
PATH = "dev.maef.bundle.path"
MAX_BLOB_BYTES = 256 * 1024 * 1024
MAX_FILES = 20_000
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REF = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)@v([1-9][0-9]*)$")
_EVIDENCE_LINE = re.compile(r"^- evidence: experiment (\S+), arm (\S+) \((\S+)\), arm digest (\S+)$", re.M)
_GATE_LINE = re.compile(r"^- gate: (.+)$", re.M)
_DIGEST_LINE = re.compile(r"^- definition digest: ([0-9a-f]{64})$", re.M)
_COMPONENT_DIRS = ("components", "skills", "prompts", "plugins")
_ROOTS = ("agents", *_COMPONENT_DIRS, "mcp-servers", "sandbox-profiles")


class BundleError(Exception):
    """The bundle cannot be made, or is not safe or intact enough to install."""


# --- secrets: refuse to pack anything that looks like one ---

_SECRET_NAMES = re.compile(
    r"(^|/)(\.env(\..*)?|.*\.env|.*\.(key|pem|p12|pfx|jks|keystore|secret|secrets)|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?"
    r"|\.netrc|\.npmrc|\.pypirc|credentials(\..*)?|\.git-credentials)$",
    re.I,
)
_SECRET_CONTENT = (
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(rb"\bsk-[A-Za-z0-9]{32,}"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(rb"\bxox[abprs]-[A-Za-z0-9-]{20,}"),
)


def secret_problems(files: dict[str, bytes]) -> list[str]:
    """One line per file whose name or content looks like a secret (a .env, a key file, a private key block, a
    provider token)."""
    out = []
    for name, data in sorted(files.items()):
        if _SECRET_NAMES.search(name):
            out.append(f"{name}: the file name looks like a secret")
        elif any(p.search(data) for p in _SECRET_CONTENT):
            out.append(f"{name}: the content looks like a secret (a key or token)")
    return out


# --- safe paths and archives ---


def _safe_rel(name: str) -> str:
    """The path unchanged when it is a plain relative path inside its folder, else BundleError."""
    parts = name.split("/")
    if (
        not name
        or len(name) > 300
        or name.startswith("/")
        or "\\" in name
        or any(ord(c) < 32 for c in name)
        or any(p in ("", ".", "..") for p in parts)
    ):
        raise BundleError(f"unsafe path in the bundle: {name[:80]!r} (absolute paths and `..` are refused)")
    return name


def _read_tar(data: bytes | io.BufferedIOBase, what: str, *, gz: bool) -> dict[str, bytes]:
    """The regular files of a tar, by path. Links, devices, absolute paths and `..` are refused: the archive is
    read into memory, never extracted, so nothing can land outside the caller's chosen place."""
    files: dict[str, bytes] = {}
    total = 0
    source = io.BytesIO(data) if isinstance(data, bytes) else data
    try:
        opened = tarfile.open(fileobj=source, mode="r:gz" if gz else "r:")  # noqa: SIM115  # used as a context manager below
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise BundleError(f"{what}: not a readable tar ({type(exc).__name__})") from None
    with opened as tar:
        try:
            for member in tar:
                name = member.name.removeprefix("./")
                if member.isdir():
                    if name:
                        _safe_rel(name.rstrip("/"))
                    continue
                if not member.isreg():
                    kind = "symlink or hardlink" if member.issym() or member.islnk() else "special file"
                    raise BundleError(f"{what}: {name[:80]!r} is a {kind}: refused")
                _safe_rel(name)
                total += member.size
                if member.size > MAX_BLOB_BYTES or total > 4 * MAX_BLOB_BYTES or len(files) >= MAX_FILES:
                    raise BundleError(f"{what}: too large")
                handle = tar.extractfile(member)
                files[name] = handle.read() if handle is not None else b""
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise BundleError(f"{what}: unreadable tar ({type(exc).__name__})") from None
    return files


# --- making a bundle ---


@dataclass(frozen=True)
class Bundle:
    ref: str  # NAME@vN
    digest: str  # the released definition digest, sha256:...
    path: Path
    blobs: int
    components: tuple[str, ...]

    def lines(self) -> list[str]:
        return [
            f"bundled {self.ref} (definition {self.digest}) into {self.path}",
            f"  {self.blobs} blobs; components: {', '.join(self.components) or 'none'}",
            "  left out: model profiles, sandbox images (by reference only), secrets, run data",
        ]


def _tree_files(folder: Path) -> dict[str, bytes]:
    """Every regular file below `folder`; a symlink or special file is refused."""
    out: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for d in dirnames:
            if (Path(dirpath) / d).is_symlink():
                raise BundleError(f"{Path(dirpath, d).relative_to(folder).as_posix()}: a symlink cannot be bundled")
        for f in sorted(filenames):
            p = Path(dirpath) / f
            if p.is_symlink() or not p.is_file():
                raise BundleError(f"{p.relative_to(folder).as_posix()}: not a regular file, cannot be bundled")
            out[p.relative_to(folder).as_posix()] = p.read_bytes()
    return out


def _checkout(root: Path, sha: str, names: list[str], dest: Path) -> None:
    """The listed project paths as of commit `sha`, written into `dest` (same relative layout)."""
    top = GitRepo(root).toplevel()
    prefix = root.resolve().relative_to(top).as_posix()
    prefix = "" if prefix == "." else prefix + "/"
    specs = [prefix + n for n in names if run_git(top, "ls-tree", "--name-only", sha, "--", prefix + n).strip()]
    if not specs:
        raise BundleError(f"nothing at {sha[:12]} for {', '.join(names)}")
    archive = run_git(top, "archive", "--format=tar", sha, "--", *specs, timeout=120)
    for name, data in _read_tar(archive, "the release revision", gz=False).items():
        rel = name.removeprefix(prefix)
        target = dest / _safe_rel(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _report_digest(root: Path, experiment: str) -> str | None:
    """The stored report's digest, when this project's ledger is here to say; None otherwise."""
    target = os.environ.get("MAEF_DB") or str(root / "runs" / "maef.db")
    if target.startswith(("postgres://", "postgresql://")) or not Path(target).is_file():
        return None
    try:
        from .ledger import Ledger

        stored = Ledger.open(target).latest_experiment_report(experiment, "json")
    except Exception:  # noqa: BLE001  # an unreadable ledger only costs the evidence its report digest
        return None
    return None if stored is None else str(stored.get("content_digest") or stored["digest"])


def _requirements(pinned) -> dict[str, Any]:
    """What the install's model profile must provide: capability fields only, never an endpoint or a credential."""
    agent, profile = pinned.agent, pinned.profile
    return {
        "model_profile": agent.runtime.model_profile,
        "capabilities": {
            "tool_calling": bool(agent.tools or agent.mcp_servers),
            "input_modalities": list(profile.capabilities.input_modalities),
            "streaming": bool(profile.capabilities.streaming),
        },
        "sandbox_profile": agent.runtime.sandbox_profile if pinned.sandbox is not None else None,
        "sandbox_image": pinned.sandbox.image if pinned.sandbox is not None else None,
    }


class _Blobs:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {EMPTY_DIGEST: EMPTY_CONFIG}

    def put(self, data: bytes, media_type: str, **annotations: str) -> dict[str, Any]:
        digest = sha256_digest(data)
        self.data[digest] = data
        out: dict[str, Any] = {"mediaType": media_type, "digest": digest, "size": len(data)}
        if annotations:
            out["annotations"] = annotations
        return out


def _manifest(
    artifact_type: str, layers: list[dict[str, Any]], annotations: dict[str, str], subject: dict[str, Any] | None
) -> bytes:
    document: dict[str, Any] = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "artifactType": artifact_type,
        "config": {"mediaType": EMPTY_MEDIA_TYPE, "digest": EMPTY_DIGEST, "size": len(EMPTY_CONFIG)},
        "layers": layers,
        "annotations": annotations,
    }
    if subject is not None:
        document["subject"] = subject
    return canonical_json(document)


def make_bundle(root: Path, ref: str, output: Path) -> Bundle:
    """Bundle the release `NAME@vN` of the project at `root` into `output` (a directory, or a `.tar` file)."""
    from .experiments import project_definitions

    match = _REF.fullmatch(ref)
    if match is None:
        raise BundleError(f"{ref!r} is not NAME@vN (for example research-analyst@v1)")
    name, version = match.group(1), int(match.group(2))
    root = Path(root).resolve()
    output = Path(output)
    if output.exists() and (output.is_file() or any(output.iterdir())):
        raise BundleError(f"{output} already exists: bundle into a new path")
    tag = f"agent/{name}/v{version}"
    try:
        sha = GitRepo(root).resolve_revision(tag)
    except GitError:
        raise BundleError(f"no release tag {tag}: promote, merge and `maef agent tag {name}` first") from None
    with tempfile.TemporaryDirectory(prefix=".maef-bundle-") as scratch:
        tmp = Path(scratch)
        try:
            _checkout(root, sha, [f"agents/{name}", *_COMPONENT_DIRS, "mcp-servers", "sandbox-profiles"], tmp)
        except (GitError, BundleError) as exc:
            raise BundleError(f"cannot read {tag}: {exc}") from None
        agent_yaml = tmp / "agents" / name / "agent.yaml"
        if not agent_yaml.is_file():
            raise BundleError(f"{tag} has no agents/{name}/agent.yaml")
        profile_id = yaml.safe_load(agent_yaml.read_text(encoding="utf-8"))["runtime"]["model_profile"]
        live = root / "model-profiles" / f"{profile_id}.yaml"
        if not live.is_file():
            raise BundleError(f"model profile {profile_id} is not in this project: it is needed to pin the definition")
        (tmp / "model-profiles").mkdir()
        shutil.copy(live, tmp / "model-profiles" / live.name)  # pins the definition; never packed
        try:
            pinned = project_definitions(tmp).resolve(name)
        except Exception as exc:  # noqa: BLE001  # any resolve failure is the same refusal
            raise BundleError(f"cannot pin {tag}: {exc}") from None
        notes = tmp / "agents" / name / "RELEASES" / f"v{version}.md"
        if not notes.is_file():
            raise BundleError(f"{tag} has no release notes agents/{name}/RELEASES/v{version}.md")
        notes_text = notes.read_text(encoding="utf-8")
        recorded = _DIGEST_LINE.search(notes_text)
        if recorded is None or recorded.group(1) != pinned.definition_digest:
            raise BundleError(
                f"{tag}: the definition at the tag hashes to {pinned.definition_digest}, the release notes say "
                f"{recorded.group(1) if recorded else 'nothing'}: refusing to bundle"
            )
        agent_files = _tree_files(tmp / "agents" / name)
        components: list[tuple[Any, dict[str, bytes]]] = []
        for c in pinned.components:
            if c.path is None or not (tmp / c.path).is_dir():
                raise BundleError(f"component {c.source} is not in {tag}: cannot bundle it")
            components.append((c, _tree_files(tmp / c.path)))
        mcp_files = {}
        for server_id, data in sorted(pinned.mcp_bytes.items()):
            on_disk = tmp / "mcp-servers" / f"{server_id}.yaml"
            if on_disk.is_file() and on_disk.read_bytes() == data:  # a component's manifest travels with it
                mcp_files[f"mcp-servers/{server_id}.yaml"] = data
        sandbox_files = {}
        if pinned.sandbox is not None:
            on_disk = tmp / "sandbox-profiles" / f"{pinned.sandbox.id}.yaml"
            if on_disk.is_file():
                sandbox_files[f"sandbox-profiles/{pinned.sandbox.id}.yaml"] = on_disk.read_bytes()
        everything = {f"agents/{name}/{k}": v for k, v in agent_files.items()}
        for c, files in components:
            everything.update({f"{c.path}/{k}": v for k, v in files.items()})
        everything.update(mcp_files)
        everything.update(sandbox_files)
        if problems := secret_problems(everything):
            raise BundleError("refusing to bundle what looks like a secret:\n  " + "\n  ".join(problems))

        digest = "sha256:" + pinned.definition_digest
        blobs = _Blobs()
        layers = [
            blobs.put(
                tar_gzip(agent_files),
                TREE_MEDIA_TYPE,
                **{ANNOTATION_TITLE: f"agent/{name}", ROLE: "agent", PATH: f"agents/{name}"},
            )
        ]
        for c, files in components:
            layers.append(
                blobs.put(
                    tar_gzip(files),
                    TREE_MEDIA_TYPE,
                    **{
                        ANNOTATION_TITLE: f"{c.kind}/{c.name}",
                        ANNOTATION_VERSION: c.version,
                        MAEF_DIGEST: c.digest,
                        ROLE: "component",
                        PATH: c.path,
                    },
                )
            )
        for path, data in {**mcp_files, **sandbox_files}.items():
            role = "mcp-server" if path.startswith("mcp-servers/") else "sandbox-profile"
            layers.append(
                blobs.put(data, YAML_MEDIA_TYPE, **{ANNOTATION_TITLE: Path(path).name, ROLE: role, PATH: path})
            )
        layers.append(
            blobs.put(
                canonical_json(_requirements(pinned)),
                REQUIREMENTS_MEDIA_TYPE,
                **{ANNOTATION_TITLE: "requirements.json", ROLE: "requirements"},
            )
        )
        main = _manifest(
            BUNDLE_TYPE,
            layers,
            {ANNOTATION_TITLE: name, ANNOTATION_VERSION: f"v{version}", MAEF_KIND: "bundle", MAEF_DIGEST: digest},
            None,
        )
        main_descriptor = {"mediaType": MANIFEST_MEDIA_TYPE, "digest": sha256_digest(main), "size": len(main)}
        blobs.data[main_descriptor["digest"]] = main
        found = _EVIDENCE_LINE.search(notes_text)
        gate = _GATE_LINE.search(notes_text)
        experiment = found.group(1) if found else None
        evidence = {
            "agent": name,
            "release": f"v{version}",
            "tag": tag,
            "revision": sha,
            "definition_digest": digest,
            "experiment": experiment,
            "arm": found.group(2) if found else None,
            "verdict": found.group(3) if found else None,
            "arm_digest": found.group(4) if found else None,
            "report_digest": _report_digest(root, experiment) if experiment else None,
            "gate": gate.group(1) if gate else None,
            "release_notes_digest": sha256_digest(notes.read_bytes()),
        }
        referrer = _manifest(
            EVIDENCE_TYPE,
            [blobs.put(canonical_json(evidence), EVIDENCE_MEDIA_TYPE, **{ANNOTATION_TITLE: "evidence.json"})],
            {ANNOTATION_TITLE: f"{name}-evidence", MAEF_KIND: "release-evidence"},
            main_descriptor,
        )
        referrer_descriptor = {
            "mediaType": MANIFEST_MEDIA_TYPE,
            "digest": sha256_digest(referrer),
            "size": len(referrer),
        }
        blobs.data[referrer_descriptor["digest"]] = referrer
        index = canonical_json(
            {
                "schemaVersion": 2,
                "mediaType": INDEX_MEDIA_TYPE,
                "manifests": [
                    {**main_descriptor, "artifactType": BUNDLE_TYPE, "annotations": {ANNOTATION_REF_NAME: ref}},
                    {**referrer_descriptor, "artifactType": EVIDENCE_TYPE},
                ],
            }
        )
    layout = {
        "oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
        "index.json": index,
        **{f"blobs/sha256/{d.removeprefix('sha256:')}": b for d, b in blobs.data.items()},
    }
    _write_layout(layout, output)
    return Bundle(ref, digest, output, len(blobs.data), tuple(f"{c.kind}/{c.name}@{c.version}" for c, _ in components))


def _write_layout(layout: dict[str, bytes], output: Path) -> None:
    if output.suffix == ".tar":
        output.parent.mkdir(parents=True, exist_ok=True)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name in sorted(layout):
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.mtime = len(layout[name]), 0o644, 0
                tar.addfile(info, io.BytesIO(layout[name]))
        tmp = output.with_name(output.name + ".tmp")
        tmp.write_bytes(buffer.getvalue())
        tmp.replace(output)
        return
    for name, data in layout.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


# --- reading and verifying a bundle ---


def _read_layout(path: Path) -> dict[str, bytes]:
    """The layout's files by path (`oci-layout`, `index.json`, `blobs/sha256/<hex>`), and nothing else."""
    if path.is_symlink():
        raise BundleError(f"{path}: a symlink is not a bundle")
    if path.is_dir():
        files: dict[str, bytes] = {}
        for dirpath, dirnames, filenames in os.walk(path):
            for entry in [*dirnames, *filenames]:
                if (Path(dirpath) / entry).is_symlink():
                    raise BundleError(f"{Path(dirpath, entry).relative_to(path).as_posix()}: a symlink in a bundle")
            for f in filenames:
                p = Path(dirpath) / f
                if p.stat().st_size > MAX_BLOB_BYTES:
                    raise BundleError(f"{p.name}: too large")
                files[p.relative_to(path).as_posix()] = p.read_bytes()
    elif path.is_file():
        with path.open("rb") as handle:
            files = _read_tar(handle, str(path), gz=False)
    else:
        raise BundleError(f"{path}: no such bundle")
    for name in files:
        _safe_rel(name)
        if name not in ("oci-layout", "index.json") and not re.fullmatch(r"blobs/sha256/[0-9a-f]{64}", name):
            raise BundleError(f"{name}: not part of an OCI image layout: refused")
    return files


@dataclass
class Verified:
    ref: str
    name: str
    version: str
    digest: str  # the released definition digest
    layers: list[dict[str, Any]]
    blobs: dict[str, bytes]
    requirements: dict[str, Any]
    evidence: dict[str, Any] | None


def _fetch(blobs: dict[str, bytes], descriptor: dict[str, Any], what: str) -> bytes:
    digest = descriptor.get("digest")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise BundleError(f"{what}: {digest!r} is not a sha256 digest")
    data = blobs.get(digest)
    if data is None:
        raise BundleError(f"blob {digest} ({what}) is missing from the bundle")
    if descriptor.get("size") != len(data):
        raise BundleError(f"blob {digest} ({what}): the size {len(data)} is not the recorded {descriptor.get('size')}")
    return data


def verify_bundle(path: Path) -> Verified:
    """Read the bundle and check every blob and the whole chain; BundleError names the first bad blob."""
    files = _read_layout(Path(path))
    blobs: dict[str, bytes] = {}
    for name, data in files.items():
        if name.startswith("blobs/sha256/"):
            claimed = "sha256:" + name.rsplit("/", 1)[1]
            if sha256_digest(data) != claimed:
                raise BundleError(
                    f"checksum mismatch: blob {claimed} does not hash to its digest (tampered or damaged)"
                )
            blobs[claimed] = data
    if files.get("oci-layout") is None or json.loads(files["oci-layout"] or b"{}").get("imageLayoutVersion") != "1.0.0":
        raise BundleError("not an OCI image layout: oci-layout is missing or not version 1.0.0")
    try:
        index = json.loads(files["index.json"])
        entries = index["manifests"]
    except (KeyError, ValueError, TypeError):
        raise BundleError("index.json is missing or unreadable") from None
    referenced = {EMPTY_DIGEST}
    manifests: dict[str, dict[str, Any]] = {}
    for entry in entries:
        raw = _fetch(blobs, entry, "manifest in index.json")
        referenced.add(entry["digest"])
        manifests[entry["digest"]] = json.loads(raw)
    mains = [(d, m) for d, m in manifests.items() if m.get("artifactType") == BUNDLE_TYPE]
    if len(mains) != 1:
        raise BundleError("the index must hold exactly one bundle manifest")
    main_digest, main = mains[0]
    layers = main.get("layers") or []
    for layer in layers:
        _fetch(blobs, layer, f"layer {(layer.get('annotations') or {}).get(ANNOTATION_TITLE, '?')}")
        referenced.add(layer["digest"])
    evidence = None
    for digest, manifest in manifests.items():
        if digest == main_digest:
            continue
        if (manifest.get("subject") or {}).get("digest") != main_digest:
            raise BundleError(f"manifest {digest} does not refer to the bundle manifest")
        for layer in manifest.get("layers") or []:
            data = _fetch(blobs, layer, "release evidence")
            referenced.add(layer["digest"])
            if layer.get("mediaType") == EVIDENCE_MEDIA_TYPE:
                evidence = json.loads(data)
    if extra := sorted(set(blobs) - referenced):
        raise BundleError(f"blob {extra[0]} is not referenced by the bundle: refused")
    annotations = main.get("annotations") or {}
    digest = annotations.get(MAEF_DIGEST, "")
    ref = next((e["annotations"][ANNOTATION_REF_NAME] for e in entries if e["digest"] == main_digest), "")
    requirements = next(
        (
            json.loads(blobs[layer["digest"]])
            for layer in layers
            if (layer.get("annotations") or {}).get(ROLE) == "requirements"
        ),
        {},
    )
    if not _DIGEST.fullmatch(digest) or not _REF.fullmatch(ref):
        raise BundleError("the bundle manifest has no definition digest or reference name")
    return Verified(
        ref, annotations.get(ANNOTATION_TITLE, ""), annotations.get(ANNOTATION_VERSION, ""), digest, layers, blobs,
        requirements, evidence,
    )  # fmt: skip


# --- installing ---


@dataclass(frozen=True)
class Installed:
    ref: str
    digest: str
    project: Path
    written: tuple[str, ...]
    unchanged: tuple[str, ...]
    requirements: dict[str, Any]
    notes: tuple[str, ...] = ()

    def lines(self) -> list[str]:
        out = [f"installed {self.ref} (definition {self.digest}) into {self.project}"]
        out += [f"  wrote {p}" for p in self.written]
        out += [f"  same  {p}" for p in self.unchanged]
        out += [f"  note  {n}" for n in self.notes]
        caps = self.requirements.get("capabilities") or {}
        needs = []
        if caps.get("tool_calling"):
            needs.append("tool calling")
        if "image" in (caps.get("input_modalities") or []):
            needs.append("image input")
        if caps.get("streaming"):
            needs.append("streaming")
        profile = self.requirements.get("model_profile", "?")
        out.append(
            f"  needs a model profile named {profile} with {', '.join(needs) or 'text in, text out'} "
            "(you provide the endpoint and credentials)"
        )
        if self.requirements.get("sandbox_image"):
            out.append(f"  sandbox image {self.requirements['sandbox_image']} is not packed: it is pulled by reference")
        return out


def _plan(verified: Verified) -> dict[str, bytes]:
    """The project files the bundle installs, by project-relative path, all checked."""
    name = verified.name
    if not name or not set(name) <= _ID_CHARS:
        raise BundleError(f"{name!r} is not a usable agent id")
    plan: dict[str, bytes] = {}
    for layer in verified.layers:
        notes = layer.get("annotations") or {}
        role, base = notes.get(ROLE), notes.get(PATH, "")
        if role == "requirements":
            continue
        _safe_rel(base)
        top = base.split("/")[0]
        if top not in _ROOTS or (role == "agent" and base != f"agents/{name}"):
            raise BundleError(
                f"{base}: a bundle installs only under agents/{name}, component folders, mcp-servers, sandbox-profiles"
            )
        if role == "agent" or role == "component":
            if layer.get("mediaType") != TREE_MEDIA_TYPE:
                raise BundleError(f"{base}: expected a tree layer")
            for rel, data in _read_tar(verified.blobs[layer["digest"]], base, gz=True).items():
                plan[f"{base}/{_safe_rel(rel)}"] = data
        elif role in ("mcp-server", "sandbox-profile"):
            if base.count("/") != 1:
                raise BundleError(f"{base}: unexpected path")
            plan[base] = verified.blobs[layer["digest"]]
        else:
            raise BundleError(f"layer with unknown role {role!r}")
    if f"agents/{name}/agent.yaml" not in plan:
        raise BundleError("the bundle has no agent.yaml")
    if problems := secret_problems(plan):
        raise BundleError(
            "the bundle holds what looks like a secret, refusing to install it:\n  " + "\n  ".join(problems)
        )
    return plan


def _guard_target(project: Path, rel: str) -> Path:
    """The destination of `rel` under `project`, never through a symlink and never outside it."""
    dest = project / rel
    walk = project
    for part in rel.split("/"):
        walk = walk / part
        if walk.is_symlink():
            raise BundleError(f"{rel}: the project path goes through a symlink: refused")
    if not dest.resolve().is_relative_to(project.resolve()):
        raise BundleError(f"{rel}: resolves outside the project: refused")
    return dest


def install_bundle(path: Path, project: Path, *, force: bool = False) -> Installed:
    """Verify the bundle at `path`, then unpack it into `project`. Nothing is written until everything checks."""
    verified = verify_bundle(path)
    plan = _plan(verified)
    project = Path(project)
    if not project.is_dir():
        raise BundleError(f"{project}: not a folder")
    targets = {rel: _guard_target(project, rel) for rel in plan}
    changed = [rel for rel, t in targets.items() if not (t.is_file() and t.read_bytes() == plan[rel])]
    clashes = [rel for rel in changed if targets[rel].exists() or targets[rel].is_symlink()]
    if clashes and not force:
        shown = ", ".join(clashes[:5]) + (f" and {len(clashes) - 5} more" if len(clashes) > 5 else "")
        raise BundleError(f"refusing to overwrite {shown}: --force replaces them")
    for rel in changed:
        dest = targets[rel]
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".maef-tmp")
        tmp.write_bytes(plan[rel])
        tmp.replace(dest)
    notes = _after_install(project, verified)
    return Installed(
        verified.ref, verified.digest, project, tuple(sorted(changed)),
        tuple(sorted(set(plan) - set(changed))), verified.requirements, tuple(notes),
    )  # fmt: skip


def _after_install(project: Path, verified: Verified) -> list[str]:
    """Lock the installed agent's components, and say whether the definition digest matches the release."""
    from . import lockfile
    from .experiments import project_definitions

    notes: list[str] = []
    definitions = project_definitions(project)
    agent = definitions.agents.get_agent(verified.name)
    if agent is not None and agent.components:
        try:
            new, _changes, warnings = lockfile.compute_lock(definitions, lockfile.read_lock(project))
            lockfile.write_lock(project, new)
            notes.append(f"{lockfile.LOCK_FILE} updated ({len(new.agents)} entries)")
            notes += [f"warning: {w}" for w in warnings]
        except (lockfile.LockError, lockfile.LockingError) as exc:
            notes.append(f"warning: {lockfile.LOCK_FILE} not updated: {exc}; run `maef lock`")
    try:
        pinned = definitions.resolve(verified.name)
    except Exception as exc:  # noqa: BLE001  # no model profile yet is the usual reason
        notes.append(f"definition digest not checked here yet ({exc}); `maef run` will show {verified.digest}")
        return notes
    if pinned.dirty:
        notes.append(
            "commit the installed files before `maef run`: a run refuses an agent folder with uncommitted changes"
        )
    if "sha256:" + pinned.definition_digest != verified.digest:
        notes.append(
            f"warning: the installed definition hashes to sha256:{pinned.definition_digest}, not {verified.digest}"
        )
    else:
        notes.append("definition digest matches the release")
    return notes


# --- the command line ---


def run_cli(args, root_for_bundle) -> int:
    """`maef agent bundle` and `maef agent install`; prints, returns an exit code."""
    try:
        if args.agent_cmd == "bundle":
            lines = make_bundle(root_for_bundle(), args.agent, Path(args.output)).lines()
        else:
            project = Path(args.dir).resolve() if args.dir else root_for_bundle()
            lines = install_bundle(Path(args.path), project, force=args.force).lines()
    except (BundleError, GitError, OSError, ProjectNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


__all__ = ["BundleError", "install_bundle", "make_bundle", "run_cli", "secret_problems", "verify_bundle"]
