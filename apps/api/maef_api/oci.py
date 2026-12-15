"""OCI registry: push and pull components and agents as OCI artifacts, and the content-addressed blob cache.

The registry is any OCI distribution-spec 1.1 registry: Zot locally; Harbor, Artifactory, ECR, GHCR, ACR or GAR in
companies. The media types and the layout are the A.0 design (docs/AGENTS_AS_CODE.md, section 4).

Why a stdlib client and not ORAS (the A.4 decision): the `oras` CLI is a Go binary every user would have to install;
`oras-py` is a single-maintainer dependency that pulls in `requests` and `jsonschema`, and its referrers support is
unconfirmed. What MAEF needs from the distribution API - push, pull and referrers, with the standard token auth - is
small and stable, so it is written here with `urllib`, as `otel.py` is for OTLP. The real `oras` CLI is still used in
the registry test as the independent check that what MAEF pushes is a plain OCI artifact.

Auth reuses the docker/podman credential config ($REGISTRY_AUTH_FILE, ~/.docker/config.json,
~/.config/containers/auth.json, $XDG_RUNTIME_DIR/containers/auth.json). Secrets are sent only in the Authorization
header: never in a manifest, a lock or an annotation.

Interface: `parse_reference`, `RegistryClient` (manifests, blobs, referrers), `component_artifact`/`agent_artifact`
(build the manifest), `push_component`/`push_agent`, `pull`, `default_cache`, `sha256_digest`.
"""

import base64
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .components import YAML_KINDS, ResolvedComponent, load_component, resolve_components
from .manifest import canonical_json
from .models import AgentDefinition
from .project import ProjectNotFoundError, project_root

# --- media types and annotations (A.0 design, section 4) ---

MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
EMPTY_MEDIA_TYPE = "application/vnd.oci.empty.v1+json"
# The empty descriptor the OCI artifacts guidelines require as `config`: `{}`, 2 bytes.
EMPTY_DIGEST = "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
EMPTY_CONFIG = b"{}"
TREE_MEDIA_TYPE = "application/vnd.maef.tree.v1.tar+gzip"
YAML_MEDIA_TYPE = "application/yaml"
MARKDOWN_MEDIA_TYPE = "text/markdown"
AGENT_MEDIA_TYPE = "application/vnd.maef.agent.v1"
LOCK_MEDIA_TYPE = "application/vnd.maef.lock-fragment.v1+json"

ANNOTATION_TITLE = "org.opencontainers.image.title"
ANNOTATION_VERSION = "org.opencontainers.image.version"
ANNOTATION_SOURCE = "org.opencontainers.image.source"
ANNOTATION_REVISION = "org.opencontainers.image.revision"
ANNOTATION_CREATED = "org.opencontainers.image.created"
MAEF_KIND = "dev.maef.kind"
MAEF_DIGEST = "dev.maef.digest"

_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_REPOSITORY = re.compile(r"^[a-z0-9]+(?:(?:[._-]|/)[a-z0-9]+)*$")
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024  # the distribution spec's recommended manifest size limit


def artifact_type(kind: str) -> str:
    return f"application/vnd.maef.{kind}.v1"


def sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def rfc3339(moment: datetime | None = None) -> str:
    return (moment or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")


class OciError(ValueError):
    """A reference, artifact or registry answer is not what MAEF expects."""


# --- references ---


@dataclass(frozen=True)
class Reference:
    """`<registry>/<repository>:<tag>` or `<registry>/<repository>@sha256:...`; `oci://` is accepted and dropped."""

    registry: str
    repository: str
    tag: str = ""
    digest: str = ""

    def __post_init__(self) -> None:
        if bool(self.tag) == bool(self.digest):
            raise OciError(f"{self}: give exactly one of a tag or a digest")
        if self.tag and not _TAG.match(self.tag):
            raise OciError(f"{self.tag!r} is not a valid tag")
        if self.digest and not _DIGEST.match(self.digest):
            raise OciError(f"{self.digest!r} is not a sha256 digest")
        if not self.repository or not _REPOSITORY.match(self.repository):
            raise OciError(f"{self.repository!r} is not a repository name")

    @property
    def reference(self) -> str:
        return self.tag or self.digest

    def __str__(self) -> str:
        return f"{self.registry}/{self.repository}{':' + self.tag if self.tag else '@' + self.digest}"

    def in_repository(self, repository: str, tag: str) -> "Reference":
        """The same registry, another repository and tag (a component of an agent, for example)."""
        return Reference(self.registry, repository, tag=tag)


def parse_reference(text: str) -> Reference:
    """Parse `<registry>/<repo>:<tag>`, `<registry>/<repo>@sha256:...` or the same with an `oci://` prefix.

    The registry host is explicit (it has a dot, a port or is `localhost`): MAEF does not guess Docker Hub, because
    an enterprise push must never silently go to the wrong registry.
    """
    raw = text.removeprefix("oci://")
    name, _, digest = raw.partition("@")
    if digest:
        return Reference(*_split_name(name), digest=digest)
    name, _, tag = name.rpartition(":")
    if not tag or "/" in tag:  # no tag: the colon belonged to a host:port
        raise OciError(f"{text!r}: no tag or digest (use <registry>/<repo>:<tag> or @sha256:...)")
    return Reference(*_split_name(name), tag=tag)


def _split_name(name: str) -> tuple[str, str]:
    registry, slash, repository = name.partition("/")
    first = registry
    if not slash or not repository or not ("." in first or ":" in first or first == "localhost"):
        raise OciError(f"{name!r}: expected <registry-host>/<repository> (the registry host is explicit)")
    return registry, repository


# --- credentials, from the docker and podman config ---


@dataclass(frozen=True)
class Credential:
    username: str = ""
    password: str = ""
    identity_token: str = ""

    def __repr__(self) -> str:  # never print a secret
        return f"Credential(username={self.username!r}, password=..., identity_token=...)"


def auth_files() -> list[Path]:
    """The standard credential files, in the order docker and podman tools read them."""
    files: list[Path] = []
    explicit = os.environ.get("REGISTRY_AUTH_FILE")
    if explicit:
        files.append(Path(explicit).expanduser())
    docker_config = Path(os.environ.get("DOCKER_CONFIG", "~/.docker")).expanduser()
    files.append(docker_config / "config.json")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        files.append(Path(runtime) / "containers" / "auth.json")
    files.append(Path("~/.config/containers/auth.json").expanduser())
    return files


def _registry_key(key: str) -> str:
    """`https://index.docker.io/v1/` -> `index.docker.io`, `ghcr.io` -> `ghcr.io`."""
    key = key.strip()
    key = urllib.parse.urlsplit(key).netloc if "://" in key else key.split("/")[0]
    return key.lower()


def credential_for(host: str, *, files: Iterable[Path] | None = None) -> Credential | None:
    """The credential for `host` from the first config that has one; None means anonymous.

    `credHelpers` and `credsStore` are refused: they need an external helper binary, and MAEF will not run one.
    """
    wanted = host.lower()
    for path in files if files is not None else auth_files():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        helpers = data.get("credHelpers") or {}
        store = data.get("credsStore")
        if isinstance(helpers, dict) and wanted in {_registry_key(k) for k in helpers}:
            raise OciError(
                f"{path} uses a credential helper for {host}: MAEF does not run helpers. "
                "Run `docker login " + host + "` into a plain config, or set REGISTRY_AUTH_FILE."
            )
        if store and not data.get("auths"):
            raise OciError(
                f"{path} uses the credential store {store!r}: MAEF does not run helpers. "
                "Set REGISTRY_AUTH_FILE to a plain auth.json (podman login), or run `docker login` without a store."
            )
        auths = data.get("auths") or {}
        if not isinstance(auths, dict):
            continue
        matches = [k for k in auths if _registry_key(k) == wanted]
        if not matches:
            continue
        entry = auths[matches[0]] or {}
        if not isinstance(entry, dict):
            continue
        token = entry.get("identitytoken") or entry.get("identityToken") or ""
        if token:
            return Credential(username=entry.get("username", ""), identity_token=token)
        user, secret = entry.get("username", ""), entry.get("password", "")
        if entry.get("auth"):
            try:
                user, _, secret = base64.b64decode(entry["auth"]).decode("utf-8").partition(":")
            except (ValueError, UnicodeDecodeError):
                continue
        if user or secret:
            return Credential(username=user, password=secret)
    return None


# --- the registry client ---


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a blob redirect (a registry to its storage backend) but never carry the Authorization header to
    another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.remove_header("Authorization")
        return new


def _challenge(header: str) -> tuple[str, dict[str, str]]:
    """`Bearer realm="...",service="...",scope="..."` -> ("bearer", {...}); `Basic realm="..."` -> ("basic", {})."""
    scheme, _, rest = header.partition(" ")
    params = dict(re.findall(r'(\w+)="([^"]*)"', rest))
    return scheme.lower(), params


@dataclass
class RegistryClient:
    """A distribution-spec 1.1 client for one registry host. One instance talks to one registry.

    `plain_http` defaults to http for localhost/127.0.0.1 (a local Zot) and https everywhere else. Credentials come
    from the docker/podman config; a 401 challenge is answered by a basic retry or by fetching a bearer token.
    """

    host: str
    plain_http: bool | None = None
    timeout: float = 60.0
    _token: str = field(default="", init=False, repr=False)
    _basic: str = field(default="", init=False, repr=False)
    _credential: Credential | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        local = self.host.split(":")[0] in ("localhost", "127.0.0.1", "::1")
        http = self.plain_http if self.plain_http is not None else local
        self._base = f"{'http' if http else 'https'}://{self.host}"
        self._opener = urllib.request.build_opener(_SafeRedirect())

    def _open(self, method: str, url: str, *, data: bytes | None = None, headers: Mapping[str, str] | None = None):
        request = urllib.request.Request(url, data=data, method=method)  # noqa: S310  http(s) only: the scheme is set in __post_init__
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        if self._token:
            request.add_header("Authorization", f"Bearer {self._token}")
        elif self._basic:
            request.add_header("Authorization", self._basic)
        return self._opener.open(request, timeout=self.timeout)

    def _authorize(self, header: str) -> None:
        """Answer a 401 challenge once: fetch a bearer token, or fall back to basic auth."""
        scheme, params = _challenge(header)
        if self._credential is None:
            self._credential = credential_for(self.host)
        if scheme == "basic":
            if self._credential is None:
                raise OciError(f"{self.host} wants basic auth but no credential is configured")
            pair = f"{self._credential.username}:{self._credential.password}".encode()
            self._basic = "Basic " + base64.b64encode(pair).decode()
            return
        if scheme != "bearer":
            raise OciError(f"unsupported auth challenge from {self.host}: {header!r}")
        realm = params.get("realm")
        if not realm:
            raise OciError(f"bearer challenge without a realm from {self.host}")
        query = {k: v for k, v in (("service", params.get("service")), ("scope", params.get("scope"))) if v}
        if self._credential and self._credential.username:
            query["account"] = self._credential.username
        url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(query)
        headers = {}
        if self._credential and self._credential.password:
            pair = f"{self._credential.username}:{self._credential.password}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
        try:
            with self._open("GET", url, headers=headers) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise OciError(f"token request to {realm} failed: HTTP {exc.code}") from None
        self._token = payload.get("token") or payload.get("access_token") or ""
        if not self._token:
            raise OciError(f"token response from {realm} has no token")

    def request(
        self, method: str, path: str, *, data: bytes | None = None, headers: Mapping[str, str] | None = None
    ) -> tuple[int, Mapping[str, str], bytes]:
        """One authenticated request; `path` is absolute (`/v2/...`) or a full URL. Returns (status, headers, body).

        A 404/401 error is returned as an exception only when it is not a challenge: callers that expect a missing
        blob or manifest catch OciError, and `OciHTTPError` carries the status.
        """
        url = path if path.startswith(("http://", "https://")) else self._base + path
        for attempt in (1, 2):
            try:
                with self._open(method, url, data=data, headers=headers) as response:
                    return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 1:
                    self._authorize(exc.headers.get("WWW-Authenticate", ""))
                    continue
                body = exc.read()[:400]
                raise OciHTTPError(exc.code, url, body) from None
            except urllib.error.URLError as exc:
                raise OciError(f"cannot reach {self.host}: {exc.reason}") from None
        raise OciError(f"still unauthorized at {self.host} after a token request")

    # -- blobs --

    def has_blob(self, repository: str, digest: str) -> bool:
        try:
            status, _, _ = self.request("HEAD", f"/v2/{repository}/blobs/{digest}")
        except OciHTTPError as exc:
            if exc.status == 404:
                return False
            raise
        return status == 200

    def push_blob(self, repository: str, data: bytes) -> str:
        digest = sha256_digest(data)
        if self.has_blob(repository, digest):
            return digest
        _, headers, _ = self.request("POST", f"/v2/{repository}/blobs/uploads/")
        location = headers.get("location")
        if not location:
            raise OciError("the registry did not return an upload location")
        separator = "&" if "?" in location else "?"
        url = location + separator + urllib.parse.urlencode({"digest": digest})
        self.request("PUT", url, data=data, headers={"Content-Type": "application/octet-stream"})
        return digest

    def blob(self, repository: str, digest: str) -> bytes:
        _, _, body = self.request("GET", f"/v2/{repository}/blobs/{digest}")
        if sha256_digest(body) != digest:
            raise OciError(f"blob {digest} from {repository} does not match its digest")
        return body

    # -- manifests --

    def manifest(self, repository: str, reference: str) -> tuple[bytes, str]:
        """The manifest bytes and their digest (the registry's Docker-Content-Digest, else computed)."""
        accept = f"{MANIFEST_MEDIA_TYPE}, {INDEX_MEDIA_TYPE}"
        _, headers, body = self.request(
            "GET", f"/v2/{repository}/manifests/{urllib.parse.quote(reference, safe=':')}", headers={"Accept": accept}
        )
        digest = headers.get("docker-content-digest") or sha256_digest(body)
        if digest != sha256_digest(body):
            raise OciError(f"manifest {reference} does not match its digest {digest}")
        return body, digest

    def manifest_exists(self, repository: str, reference: str) -> bool:
        try:
            self.manifest(repository, reference)
        except OciHTTPError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def put_manifest(self, repository: str, reference: str, data: bytes, media_type: str) -> str:
        if len(data) > _MAX_MANIFEST_BYTES:
            raise OciError("the manifest is larger than the registry limit")
        _, headers, _ = self.request(
            "PUT",
            f"/v2/{repository}/manifests/{urllib.parse.quote(reference, safe=':')}",
            data=data,
            headers={"Content-Type": media_type},
        )
        return headers.get("docker-content-digest") or sha256_digest(data)

    def referrers(self, repository: str, digest: str, *, artifact_type: str | None = None) -> list[dict[str, Any]]:
        """The descriptors attached to `digest` (the referrers API, or the sha256-<hex> fallback tag on a 404)."""
        path = f"/v2/{repository}/referrers/{digest}"
        if artifact_type:
            path += "?" + urllib.parse.urlencode({"artifactType": artifact_type})
        try:
            _, _, body = self.request("GET", path, headers={"Accept": INDEX_MEDIA_TYPE})
            return list(json.loads(body).get("manifests") or [])
        except OciHTTPError as exc:
            if exc.status != 404:
                raise
        fallback = "sha256-" + digest.removeprefix("sha256:")
        try:
            body, _ = self.manifest(repository, fallback)
        except OciHTTPError as exc:
            if exc.status == 404:
                return []
            raise
        descriptor = json.loads(body)
        if descriptor.get("mediaType") != INDEX_MEDIA_TYPE:
            return []
        return list(descriptor.get("manifests") or [])


class OciHTTPError(OciError):
    """A registry returned an error status; 404 means the blob or manifest does not exist."""

    def __init__(self, status: int, url: str, body: bytes = b""):
        text = body.decode("utf-8", "replace").strip()
        super().__init__(f"HTTP {status} from {url}" + (f": {text}" if text else ""))
        self.status = status


# --- artifacts: layers, manifest, and what a component or agent becomes ---


@dataclass(frozen=True)
class Layer:
    media_type: str
    data: bytes
    title: str = ""  # the file name, for a single-file layer

    @property
    def digest(self) -> str:
        return sha256_digest(self.data)

    def descriptor(self) -> dict[str, Any]:
        described = {"mediaType": self.media_type, "digest": self.digest, "size": len(self.data)}
        if self.title:
            described["annotations"] = {ANNOTATION_TITLE: self.title}
        return described


@dataclass(frozen=True)
class Artifact:
    """A manifest to push: the artifactType, the layers, and the annotations that identify it."""

    kind: str
    name: str
    version: str
    digest: str  # the content digest a pull verifies: a component digest, or an agent digest
    layers: tuple[Layer, ...]
    annotations: dict[str, str] = field(default_factory=dict)
    subject: dict[str, Any] | None = None  # a referrer: the descriptor of the artifact it is attached to
    artifact_type: str = ""  # when the artifactType is not `application/vnd.maef.<kind>.v1`

    def manifest(self) -> bytes:
        annotations = {
            ANNOTATION_TITLE: self.name,
            ANNOTATION_VERSION: self.version,
            MAEF_KIND: self.kind,
            MAEF_DIGEST: self.digest,
            **self.annotations,
        }
        document: dict[str, Any] = {
            "schemaVersion": 2,
            "mediaType": MANIFEST_MEDIA_TYPE,
            "artifactType": self.artifact_type or artifact_type(self.kind),
            "config": {"mediaType": EMPTY_MEDIA_TYPE, "digest": EMPTY_DIGEST, "size": len(EMPTY_CONFIG)},
            "layers": [layer.descriptor() for layer in self.layers],
            "annotations": annotations,
        }
        if self.subject is not None:
            document["subject"] = self.subject
        return canonical_json(document)

    def manifest_digest(self) -> str:
        return sha256_digest(self.manifest())


def tar_gzip(files: Mapping[str, bytes]) -> bytes:
    """A deterministic tar+gzip of a component folder: entries sorted by path, mtime 0, uid/gid 0, no owner
    names, no xattrs, so the same files always produce the same bytes."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in sorted(files, key=lambda n: n.encode("utf-8")):
            data = files[name]
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(buffer.getvalue(), mtime=0)


def extract_tar_gzip(data: bytes, dest: Path) -> None:
    """Extract a tree layer into `dest`; the `data` filter refuses absolute paths, `..` and special files."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")


def _source_annotations(path: Path) -> dict[str, str]:
    """`org.opencontainers.image.source` and `.revision` from git, when the path is in a repository with an
    origin. Never a local absolute path: the annotation travels to a shared registry."""
    annotations: dict[str, str] = {}
    from .gitrepo import GitError, run_git

    root = path.parent if path.is_file() else path
    try:
        toplevel = run_git(root, "rev-parse", "--show-toplevel").decode().strip()
        revision = run_git(toplevel, "rev-parse", "HEAD").decode().strip()
        origin = run_git(toplevel, "remote", "get-url", "origin").decode().strip()
    except GitError:
        return annotations
    if revision:
        annotations[ANNOTATION_REVISION] = revision
    if origin:
        annotations[ANNOTATION_SOURCE] = _browse_url(origin)
    return annotations


def _browse_url(origin: str) -> str:
    """`git@github.com:acme/maef.git` -> `https://github.com/acme/maef`."""
    match = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", origin)
    if match:
        return f"https://{match.group(1)}/{match.group(2)}"
    return origin.removesuffix(".git")


def component_artifact(path: Path | str, *, created: str | None = None) -> Artifact:
    """The OCI artifact of one component folder, as the A.0 design lays it out.

    Directory kinds (skill, prompt, plugin) are one tree tar+gzip layer, so a pull restores the folder byte for
    byte. YAML kinds (mcp-server, model-profile, sandbox-profile) are one layer per file (component.yaml and its
    payload), each named by its title annotation.
    """
    loaded = load_component(path)
    if loaded.kind in YAML_KINDS:
        layers = tuple(Layer(YAML_MEDIA_TYPE, loaded.files[name], title=name) for name in sorted(loaded.files))
    else:
        # A title lets the plain oras CLI pull the tree as one file; MAEF itself goes by the media type.
        layers = (Layer(TREE_MEDIA_TYPE, tar_gzip(loaded.files), title=f"{loaded.name}-{loaded.version}.tar.gz"),)
    annotations = {
        ANNOTATION_CREATED: created or rfc3339(),
        **_source_annotations(Path(loaded.path)),
    }
    return Artifact(loaded.kind, loaded.name, loaded.version, loaded.digest, layers, annotations)


def agent_artifact(
    path: Path | str, *, project: Path | None = None, created: str | None = None, lock: bytes | None = None
) -> tuple[Artifact, bytes]:
    """The agent artifact (agent.yaml + a lock fragment) and its lock fragment.

    The fragment records every component the agent uses: its reference as written, kind, name, version, content
    digest and the registry manifest digest, so pulling the agent pulls exactly those components. The agent's
    content digest covers both layers, so it is verifiable from the pulled artifact alone.
    """
    folder = Path(path)
    agent_yaml = folder / "agent.yaml" if folder.is_dir() else folder
    agent_yaml = agent_yaml.resolve()
    raw = agent_yaml.read_bytes()
    definition = AgentDefinition.model_validate(yaml.safe_load(raw))
    root = project or _project_or_none(agent_yaml)
    components: list[ResolvedComponent] = (
        list(resolve_components(definition.components, root).records) if root and definition.components else []
    )
    fragment = (
        json.loads(lock)
        if lock
        else {
            "version": 1,
            "components": [
                {
                    "ref": c.source,
                    "kind": c.kind,
                    "name": c.name,
                    "version": c.version,
                    "digest": c.digest,
                    "path": c.path,
                }
                for c in components
            ],
        }
    )
    lock_bytes = canonical_json(fragment)
    digest = _agent_digest(raw, lock_bytes)
    annotations = {
        ANNOTATION_CREATED: created or rfc3339(),
        **_source_annotations(agent_yaml),
    }
    layers = (
        Layer(YAML_MEDIA_TYPE, raw, title="agent.yaml"),
        Layer(LOCK_MEDIA_TYPE, lock_bytes, title="maef.lock.fragment.json"),
    )
    return Artifact("agent", definition.id, definition.version, digest, layers, annotations), lock_bytes


def _agent_digest(agent_yaml: bytes, lock: bytes) -> str:
    """The agent artifact digest: sha256 over the two layers, as components.py hashes a tree."""
    h = hashlib.sha256()
    for name, data in (("agent.yaml", agent_yaml), ("lock", lock)):
        h.update(f"{name}\0{len(data)}\0".encode())
        h.update(data)
    return "sha256:" + h.hexdigest()


def _project_or_none(start: Path) -> Path | None:
    from .project import _marked_parent

    return _marked_parent(start.resolve())


def _lock_entries(fragment: bytes) -> list[dict[str, Any]]:
    data = json.loads(fragment)
    entries = data.get("components") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise OciError("the agent's lock fragment has no components list")
    return [e for e in entries if isinstance(e, dict)]


# --- push ---


@dataclass(frozen=True)
class PushResult:
    reference: Reference
    digest: str  # the component or agent content digest
    manifest_digest: str
    pushed: bool  # False when the tag already held this content (an idempotent re-push)
    components: tuple["PushResult", ...] = ()

    def lines(self) -> list[str]:
        state = "pushed" if self.pushed else "unchanged"
        return [f"{state} {self.reference} ({self.digest}, manifest {self.manifest_digest})"]


def _push_manifest(client: RegistryClient, reference: Reference, artifact: Artifact) -> PushResult:
    """Push the layers, then the manifest; a tag that already holds this content is left alone, and a tag holding
    different content is refused (a version is immutable)."""
    manifest = artifact.manifest()
    manifest_digest = sha256_digest(manifest)
    if client.manifest_exists(reference.repository, reference.reference):
        existing, existing_digest = client.manifest(reference.repository, reference.reference)
        held = json.loads(existing).get("annotations", {}).get(MAEF_DIGEST)
        if held == artifact.digest:
            # Unchanged: report the manifest that is actually in the registry, not a freshly built one
            # (its `created` annotation would give a different digest).
            return PushResult(reference, artifact.digest, existing_digest, pushed=False)
        raise OciError(
            f"{reference} already holds {held or 'an unknown artifact'}: a version is immutable, "
            f"not overwritten with {artifact.digest}. Bump the version."
        )
    for layer in artifact.layers:
        client.push_blob(reference.repository, layer.data)
    client.push_blob(reference.repository, EMPTY_CONFIG)
    client.put_manifest(reference.repository, reference.reference, manifest, MANIFEST_MEDIA_TYPE)
    return PushResult(reference, artifact.digest, manifest_digest, pushed=True)


def push_component(
    path: Path | str, target: Reference | str, *, client: RegistryClient | None = None, created: str | None = None
) -> PushResult:
    reference = parse_reference(target) if isinstance(target, str) else target
    if not reference.tag:
        raise OciError("a push needs a tag (<registry>/<repo>:<version>)")
    client = client or RegistryClient(reference.registry)
    return _push_manifest(client, reference, component_artifact(path, created=created))


def push_agent(
    path: Path | str,
    target: Reference | str,
    *,
    client: RegistryClient | None = None,
    project: Path | None = None,
    created: str | None = None,
) -> PushResult:
    """Push an agent and every component it uses. Components go to `<repo>/<kind>/<name>:<version>`; the agent
    goes to the given reference, with a lock fragment naming each component's reference and manifest digest."""
    reference = parse_reference(target) if isinstance(target, str) else target
    if not reference.tag:
        raise OciError("a push needs a tag (<registry>/<repo>:<version>)")
    client = client or RegistryClient(reference.registry)
    artifact, _ = agent_artifact(path, project=project, created=created)
    pushes: list[PushResult] = []
    entries = []
    for entry in _lock_entries(artifact.layers[1].data):
        source = Path(entry.get("path") or "")
        root = project or _project_or_none(Path(path))
        if not source.is_absolute() and root is not None:
            source = root / source
        component_target = reference.in_repository(
            f"{reference.repository}/{entry['kind']}/{entry['name']}", str(entry["version"])
        )
        result = push_component(source, component_target, client=client, created=created)
        pushes.append(result)
        entries.append({**entry, "reference": str(component_target), "manifest": result.manifest_digest})
    fragment = canonical_json({"version": 1, "components": entries})
    final, _ = agent_artifact(path, project=project, created=created, lock=fragment)
    agent = _push_manifest(client, reference, final)
    return PushResult(agent.reference, agent.digest, agent.manifest_digest, agent.pushed, tuple(pushes))


def attach(
    client: RegistryClient,
    subject: Reference,
    artifact_type: str,
    media_type: str,
    title: str,
    data: bytes,
    *,
    kind: str,
) -> str:
    """Attach `data` to the artifact at `subject` as an OCI 1.1 referrer; returns the referrer's manifest digest.

    The referrer manifest carries `subject` (the target's descriptor) and is pushed under the conventional
    `sha256-<hex>` tag, so a plain `oras discover` lists it.
    """
    subject_manifest, subject_digest = client.manifest(subject.repository, subject.reference)
    layer = Layer(media_type, data, title=title)
    artifact = Artifact(
        kind=kind,
        name=title,
        version="",
        digest=layer.digest,
        layers=(layer,),
        subject={"mediaType": MANIFEST_MEDIA_TYPE, "digest": subject_digest, "size": len(subject_manifest)},
        artifact_type=artifact_type,
    )
    manifest = artifact.manifest()
    digest = sha256_digest(manifest)
    client.push_blob(subject.repository, data)
    client.push_blob(subject.repository, EMPTY_CONFIG)
    client.put_manifest(subject.repository, f"sha256-{digest.removeprefix('sha256:')}", manifest, MANIFEST_MEDIA_TYPE)
    return digest


# --- pull: verified blobs into the content-addressed cache, then extract ---


def default_cache() -> Path:
    """$MAEF_CACHE_DIR, else $XDG_CACHE_HOME/maef/oci, else ~/.cache/maef/oci."""
    explicit = os.environ.get("MAEF_CACHE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "maef" / "oci"


def cache_blob(cache: Path, data: bytes) -> str:
    """Store bytes under their digest and return it; an existing entry is verified, never overwritten."""
    digest = sha256_digest(data)
    path = cache / "blobs" / "sha256" / digest.removeprefix("sha256:")
    if path.exists():
        if sha256_digest(path.read_bytes()) != digest:
            raise OciError(f"the cache entry {path} is corrupt; remove it and pull again")
        return digest
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return digest


def cached_blob(cache: Path, digest: str) -> bytes | None:
    path = cache / "blobs" / "sha256" / digest.removeprefix("sha256:")
    if not path.is_file():
        return None
    data = path.read_bytes()
    if sha256_digest(data) != digest:
        raise OciError(f"the cache entry {path} is corrupt; remove it and pull again")
    return data


@dataclass(frozen=True)
class PullResult:
    reference: Reference
    kind: str
    name: str
    version: str
    digest: str
    manifest_digest: str
    dest: Path
    components: tuple[Path, ...] = ()


def _manifest_annotation(manifest: dict[str, Any], key: str) -> str:
    value = (manifest.get("annotations") or {}).get(key)
    if not value:
        raise OciError(f"the manifest has no {key} annotation")
    return str(value)


def pull(
    reference: Reference | str,
    *,
    dest: Path | None = None,
    project: Path | None = None,
    cache: Path | None = None,
    client: RegistryClient | None = None,
) -> PullResult:
    """Pull an artifact, verify it, cache its blobs, and write its files.

    Every blob is checked against the digest that names it and the artifact against its `dev.maef.digest`
    annotation: a mismatch is refused before anything is written. With no `dest`, a component goes to
    `<project>/components/<kind>/<name>/` and an agent to `<project>/agents/<id>/`; an agent's components are pulled
    beside it. The blobs stay in the content-addressed cache (`default_cache`).
    """
    ref = parse_reference(reference) if isinstance(reference, str) else reference
    client = client or RegistryClient(ref.registry)
    cache = cache or default_cache()
    manifest_bytes, manifest_digest = client.manifest(ref.repository, ref.reference)
    if ref.digest and manifest_digest != ref.digest:
        raise OciError(f"manifest {manifest_digest} does not match the requested digest {ref.digest}")
    cache_blob(cache, manifest_bytes)
    manifest = json.loads(manifest_bytes)
    kind = _manifest_annotation(manifest, MAEF_KIND)
    name = _manifest_annotation(manifest, ANNOTATION_TITLE)
    version = _manifest_annotation(manifest, ANNOTATION_VERSION)
    digest = _manifest_annotation(manifest, MAEF_DIGEST)
    if not _DIGEST.match(digest):
        raise OciError(f"the manifest's {MAEF_DIGEST} {digest!r} is not a sha256 digest")
    layers = manifest.get("layers") or []
    if not layers:
        raise OciError("the artifact has no layers")
    blobs = []
    for descriptor in layers:
        data = cached_blob(cache, descriptor["digest"]) or client.blob(ref.repository, descriptor["digest"])
        if sha256_digest(data) != descriptor["digest"]:
            raise OciError(f"layer {descriptor['digest']} does not match its digest")
        cache_blob(cache, data)
        blobs.append((descriptor, data))
    if kind == "agent" and any(not d.get("annotations", {}).get(ANNOTATION_TITLE) for d, _ in blobs):
        raise OciError("an agent layer has no title annotation")
    target = _destination(kind, name, dest, project)
    _extract_verified(kind, blobs, target, digest, name)
    pulled: list[Path] = []
    if kind == "agent":
        fragment = (target / "maef.lock.fragment.json").read_bytes()
        root = project or target.parents[1]
        for entry in _lock_entries(fragment):
            if entry.get("reference"):
                component_ref = parse_reference(str(entry["reference"]))
                # One client per registry host: a component may be mirrored elsewhere than its agent.
                component = pull(
                    component_ref,
                    project=root,
                    cache=cache,
                    client=client if component_ref.registry == ref.registry else None,
                )
                pulled.append(component.dest)
    return PullResult(ref, kind, name, version, digest, manifest_digest, target, tuple(pulled))


def _destination(kind: str, name: str, dest: Path | None, project: Path | None) -> Path:
    if dest is not None:
        return dest
    root = project or _project_or_default()
    if kind == "agent":
        return root / "agents" / name
    return root / "components" / kind / name


def _project_or_default() -> Path:
    try:
        return project_root()
    except ProjectNotFoundError:
        return Path.cwd()


def _extract(kind: str, blobs: Iterable[tuple[dict[str, Any], bytes]], dest: Path) -> None:
    for descriptor, data in blobs:
        if descriptor["mediaType"] == TREE_MEDIA_TYPE:
            extract_tar_gzip(data, dest)
        else:
            title = descriptor.get("annotations", {}).get(ANNOTATION_TITLE)
            if not title or "/" in title or title in (".", ".."):
                raise OciError(f"layer {descriptor['digest']} has no usable title annotation")
            dest.mkdir(parents=True, exist_ok=True)
            (dest / title).write_bytes(data)


def _extract_verified(
    kind: str, blobs: Iterable[tuple[dict[str, Any], bytes]], target: Path, digest: str, name: str
) -> None:
    """Extract into a staging folder, verify the digest, and only then write into `target`: a wrong artifact
    leaves nothing behind. The staging folder carries the artifact's own name, because a skill's folder name is
    part of its validity."""
    import shutil
    import tempfile

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".pull-", dir=target.parent))
    try:
        content = staging / name
        _extract(kind, blobs, content)
        _verify(kind, content, digest)
        shutil.copytree(content, target, dirs_exist_ok=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _verify(kind: str, dest: Path, digest: str) -> None:
    """The pulled content must hash to what the manifest claims: a wrong artifact is refused, not used."""
    if kind == "agent":
        agent_yaml = (dest / "agent.yaml").read_bytes()
        lock = (dest / "maef.lock.fragment.json").read_bytes()
        actual = _agent_digest(agent_yaml, lock)
    else:
        loaded = load_component(dest)
        actual = loaded.digest
    if actual != digest:
        raise OciError(f"pulled content hashes to {actual}, not the claimed {digest}: refused")
