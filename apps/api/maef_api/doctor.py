"""`maef doctor`: first-run checks, each OK / WARN / FAIL with a one-line fix.

Nothing here changes state. The model check calls only loopback endpoints unless `remote` is set, and it
never sends or prints a credential. The container check runs `<runtime> version` and, with `containers`,
one tiny `run --rm` of the pinned image the default sandbox profile uses. Every probe is injectable
(`Probes`) so tests need no network and no containers."""

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

import yaml

from .localsetup import PROFILE_ID, _is_loopback
from .models import ModelEndpointProfile, SandboxProfile
from .project import ProjectNotFoundError, project_root

DEFAULT_API_URL = "http://127.0.0.1:8765"
HTTP_TIMEOUT = 3.0
RUN_TIMEOUT = 120.0
OK, WARN, FAIL = "OK", "WARN", "FAIL"


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""


@dataclass
class Result:
    """What a command run returned: exit code, stdout, stderr; `rc` is None when it could not start."""

    rc: int | None
    out: str = ""
    err: str = ""


def _http_get(url: str, timeout: float) -> tuple[int | None, str]:
    """(status, body) of a GET. (None, '') when nothing answers; an HTTP error status still counts as an answer."""
    req = urllib.request.Request(url, method="GET")  # noqa: S310  url comes from the user's own profile / MAEF_API_URL
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read(65536).decode(errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, OSError, ValueError):
        return None, ""


def _run(argv: list[str], timeout: float) -> Result:
    try:
        done = subprocess.run(argv, capture_output=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL)  # noqa: S603  argv list, no shell
    except (OSError, subprocess.SubprocessError):
        return Result(None)
    return Result(done.returncode, done.stdout.decode(errors="replace"), done.stderr.decode(errors="replace"))


@dataclass
class Probes:
    http_get: Callable[[str, float], tuple[int | None, str]] = _http_get
    run: Callable[[list[str], float], Result] = _run
    which: Callable[[str], str | None] = shutil.which
    python_version: tuple[int, int] = field(default_factory=lambda: (sys.version_info.major, sys.version_info.minor))


def _check_tools(p: Probes) -> list[Check]:
    out = []
    major, minor = p.python_version
    if (major, minor) >= (3, 12):
        out.append(Check("python", OK, f"Python {major}.{minor}"))
    else:
        out.append(
            Check("python", FAIL, f"Python {major}.{minor}, need 3.12 or newer", "run it with `uv run maef ...`")
        )
    if p.which("uv"):
        out.append(Check("uv", OK, "uv found"))
    else:
        out.append(
            Check("uv", WARN, "uv not found", "install uv from https://docs.astral.sh/uv/ (needed for a checkout)")
        )
    if p.which("git"):
        out.append(Check("git", OK, "git found"))
    else:
        out.append(Check("git", FAIL, "git not found", "install git: agent definitions are pinned by git revision"))
    return out


def _project(env: Mapping[str, str]) -> tuple[list[Check], Path | None]:
    try:
        root = project_root()
    except ProjectNotFoundError:
        return [Check("project", FAIL, "no MAEF project here", "run `maef init` in an empty folder")], None
    out = [Check("project", OK, str(root))]
    profiles = root / "model-profiles"
    if (profiles / f"{PROFILE_ID}.yaml").is_file():
        out.append(Check("model profile", OK, f"model-profiles/{PROFILE_ID}.yaml"))
    elif profiles.is_dir() and any(profiles.glob("*.yaml")):
        out.append(Check("model profile", WARN, f"no {PROFILE_ID}.yaml (the starter agents use it)", "run `maef init`"))
    else:
        out.append(
            Check("model profile", FAIL, "no model profile", "run `maef init` (or `maef init --backend openrouter`)")
        )
    artifacts = Path(env.get("MAEF_ARTIFACTS_DIR") or root / "artifacts")
    out.append(
        Check("artifacts", OK, str(artifacts))
        if artifacts.is_dir() or env.get("MAEF_ARTIFACTS_URL")
        else Check("artifacts", FAIL, f"{artifacts} is missing", "run `maef init`")
    )
    db = env.get("MAEF_DB") or str(root / "runs" / "maef.db")
    if db.startswith(("postgres://", "postgresql://")) or Path(db).is_file():
        out.append(Check("database", OK, "ledger present" if not db.startswith("postg") else "postgres (not touched)"))
    else:
        out.append(Check("database", FAIL, f"{db} is missing", "run `maef init`"))
    return out, root


def _check_model(root: Path | None, remote: bool, p: Probes) -> Check:
    if root is None:
        return Check("model server", WARN, "skipped: no project", "run `maef init`")
    path = root / "model-profiles" / f"{PROFILE_ID}.yaml"
    if not path.is_file():
        return Check("model server", WARN, f"skipped: no {PROFILE_ID} profile", "run `maef init`")
    try:
        profile = ModelEndpointProfile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError):
        return Check("model server", FAIL, f"{path.name} is not a valid profile", "run `maef lint`")
    base = getattr(profile.endpoint, "base_url", None)
    if not base:
        return Check("model server", WARN, f"{profile.endpoint.kind} endpoint: not probed", "")
    if not _is_loopback(base) and not remote:
        host = urlparse(base).hostname
        return Check(
            "model server", WARN, f"{host} is a remote host: not called", "run `maef doctor --remote` to probe it"
        )
    status, _ = p.http_get(f"{base.rstrip('/')}/models", HTTP_TIMEOUT)
    where = urlparse(base).netloc
    if status is None:
        return Check(
            "model server",
            FAIL,
            f"nothing answered at {where}",
            "start your model server (e.g. `ollama serve`) or fix base_url",
        )
    if status in (401, 403):
        return Check("model server", OK, f"{where} answered HTTP {status} (reachable; a key is needed)")
    if status >= 400:
        return Check(
            "model server", WARN, f"{where} answered HTTP {status} to /models", "check base_url in the profile"
        )
    return Check("model server", OK, f"{where} answered HTTP {status}")


def _sandbox_image(root: Path | None) -> tuple[str, bool]:
    """(image, require_rootless) of the default sandbox profile; falls back to the pinned busybox."""
    candidates = [root / "sandbox-profiles" / "restricted-local.yaml"] if root else []
    for path in candidates:
        try:
            sp = SandboxProfile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
            return sp.image, sp.require_rootless
        except (OSError, ValueError, yaml.YAMLError):
            continue
    return "docker.io/library/busybox@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec", True


def _check_containers(root: Path | None, containers: bool, env: Mapping[str, str], p: Probes) -> list[Check]:
    forced = env.get("MAEF_OCI_RUNTIME")
    names = (forced,) if forced in ("podman", "docker") else ("podman", "docker")
    found = next((n for n in names if p.which(n)), None)
    if found is None:
        return [
            Check(
                "container runtime",
                WARN,
                "no podman or docker found: agents with run_command or MCP servers cannot run",
                "install Podman or Docker (the `hello` starter agent needs neither)",
            )
        ]
    if not containers:
        return [Check("container runtime", OK, f"found {found} (not tested: run `maef doctor --containers`)")]
    version = p.run([found, "version"], 30)
    if version.rc != 0:
        return [_runtime_failure(found, "version", version)]
    out = [Check("container runtime", OK, f"{found} answers `version`")]
    rootless_fmt = "{{.Host.Security.Rootless}}" if found == "podman" else "{{json .SecurityOptions}}"
    info = p.run([found, "info", "--format", rootless_fmt], 30)
    image, require_rootless = _sandbox_image(root)
    if info.rc == 0:
        rootless = info.out.strip() == "true" if found == "podman" else "rootless" in info.out
        if rootless:
            out.append(Check("rootless", OK, f"{found} is rootless"))
        else:
            out.append(
                Check(
                    "rootless",
                    FAIL if require_rootless else WARN,
                    f"{found} is rootful: sandbox profiles that require rootless are refused",
                    "use rootless Podman (https://podman.io), or rootless Docker",
                )
            )
    ran = p.run(
        [found, "run", "--rm", "--network", "none", "--pull", "missing", image, "true"]
        if found == "podman"
        else [found, "run", "--rm", "--network", "none", image, "true"],
        RUN_TIMEOUT,
    )
    out.append(
        Check("container run", OK, "ran a tiny container and removed it")
        if ran.rc == 0
        else _runtime_failure(found, "run", ran)
    )
    if ran.rc == 0:  # a bridge network is what the egress allowlist uses; podman's netavark needs nft for it
        net = p.run([found, "run", "--rm", "--network", "bridge", image, "true"], RUN_TIMEOUT)
        out.append(
            Check("container network", OK, "a container on a bridge network started")
            if net.rc == 0
            else replace(_runtime_failure(found, "run", net), name="container network")
        )
    return out


def _runtime_failure(runtime: str, step: str, result: Result) -> Check:
    text = (result.err + result.out).lower()
    if result.rc is None:
        return Check(
            "container run" if step == "run" else "container runtime",
            FAIL,
            f"could not start `{runtime} {step}`",
            f"check that {runtime} is installed and on PATH",
        )
    if "nft" in text or "netavark" in text:
        return Check(
            "container run",
            FAIL,
            "podman networking needs nftables (netavark could not run `nft`)",
            "install nftables (e.g. `sudo apt install nftables`)",
        )
    if "permission denied" in text and "docker.sock" in text:
        return Check(
            "container runtime",
            FAIL,
            "no permission to use the Docker socket",
            "add your user to the docker group, or use rootless Podman",
        )
    if "cannot connect" in text or "is the docker daemon running" in text:
        return Check(
            "container runtime",
            FAIL,
            f"{runtime} cannot reach its daemon",
            f"start {runtime} (e.g. `sudo systemctl start {runtime}`)",
        )
    last = next((ln for ln in reversed((result.err or result.out).splitlines()) if ln.strip()), "")
    return Check(
        "container run" if step == "run" else "container runtime",
        FAIL,
        f"`{runtime} {step}` failed: {last[:160]}",
        f"run `{runtime} {step}` yourself to see the full error",
    )


def _check_api(env: Mapping[str, str], p: Probes) -> Check:
    url = (env.get("MAEF_API_URL") or DEFAULT_API_URL).rstrip("/")
    where = urlparse(url).netloc
    status, body = p.http_get(f"{url}/health", HTTP_TIMEOUT)
    if status is None:
        return Check("api port", OK, f"{where}: nothing listening (free for `make api`)")
    try:
        is_maef = status == 200 and json.loads(body).get("status") == "ok" and "execution_enabled" in json.loads(body)
    except (ValueError, AttributeError):
        is_maef = False
    if is_maef:
        exec_on = json.loads(body).get("execution_enabled")
        return Check(
            "api port",
            OK if exec_on else WARN,
            f"a MAEF API answers at {where}" + ("" if exec_on else " (runs disabled)"),
            "" if exec_on else "restart it with MAEF_EXECUTION_ENABLED=1",
        )
    return Check(
        "api port",
        FAIL,
        f"{where} is in use by something that is not a MAEF API (HTTP {status} from /health)",
        "free the port, run `make api PORT=<other>` and set MAEF_API_URL to match",
    )


def _check_env(env: Mapping[str, str]) -> list[Check]:
    out = []
    for name, fix in (
        (
            "MAEF_API_TOKEN",
            "export MAEF_API_TOKEN=$(maef admin token create --name me --scopes read,runs:write,experiments:write)",
        ),
        ("MAEF_WORKER_CREDENTIAL", "export MAEF_WORKER_CREDENTIAL=$(maef admin worker create --id worker-1)"),
    ):
        out.append(Check(name, OK, "set") if env.get(name) else Check(name, WARN, "not set", fix))
    return out


def run_doctor(
    *,
    containers: bool = False,
    remote: bool = False,
    env: Mapping[str, str] | None = None,
    probes: Probes | None = None,
) -> list[Check]:
    env = os.environ if env is None else env
    p = probes or Probes()
    out = _check_tools(p)
    project_checks, root = _project(env)
    out += project_checks
    out.append(_check_model(root, remote, p))
    out += _check_containers(root, containers, env, p)
    out.append(_check_api(env, p))
    out += _check_env(env)
    return out


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == FAIL for c in checks) else 0


def render(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = []
    for c in checks:
        lines.append(f"{c.status:<4}  {c.name:<{width}}  {c.detail}")
        if c.fix and c.status != OK:
            lines.append(f"      {'':<{width}}  fix: {c.fix}")
    return "\n".join(lines)


def to_json(checks: list[Check]) -> str:
    return json.dumps({"ok": exit_code(checks) == 0, "checks": [asdict(c) for c in checks]}, indent=2)


__all__ = ["Check", "Probes", "Result", "exit_code", "render", "run_doctor", "to_json"]
