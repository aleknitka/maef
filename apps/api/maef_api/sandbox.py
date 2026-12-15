"""Sandbox seam: where a run's commands execute, isolated from the worker host.

`Sandbox.provision(profile, run_id)` returns a `Session`, one container for one run. The only
production adapter is `OciCliSandbox`, which shells out to the `podman`, `docker` or `nerdctl` CLI using
the subset they share (run/exec/rm/ps/info). It never uses a runtime API socket, and mounts
nothing into the container, except the read-only /maef directory of a harness container (H.2).
`FakeSandbox` is the in-memory adapter for tests.

Image requirements: POSIX `sh`, `cat`, `mkdir` (used by put/get), and a `sleep` that accepts
`infinity` (GNU or busybox). Container output and file contents are never logged.
"""

import contextlib
import json
import os
import posixpath
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Literal, Protocol

from . import egress_proxy
from . import model_relay as relay_source
from .models import SandboxProfile, is_pinned_image

MAX_OUTPUT_BYTES = 64 * 1024
MAX_GET_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024  # longest line a spawned process may emit
WORKSPACE = "/workspace"
ALLOW_UNPINNED_ENV = "MAEF_ALLOW_UNPINNED_IMAGES"
RELAY_SOCKET_DIR = "/run/maef-proxy"  # where the relay container sees the worker's proxy socket directory, read-only
HARNESS_DIR = "/maef"  # where a harness container sees run.json and the skills, read-only
RUNTIME_ENV = "MAEF_OCI_RUNTIME"  # the old name; MAEF_CONTAINER_RUNTIME is the documented one
CONTAINER_RUNTIME_ENV = "MAEF_CONTAINER_RUNTIME"
RUNTIMES = ("podman", "docker", "nerdctl")
# Multi-arch manifest-list digest of docker.io/library/python:3.12-alpine (amd64 + arm64), pinned
# 2026-11-23. Re-pin with `podman image ls --digests` (the list digest, not one platform's).
EGRESS_PROXY_IMAGE = "docker.io/library/python@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89"
_PROVISION_TIMEOUT = 300.0
_CLI_TIMEOUT = 30.0


class SandboxError(Exception):
    """A sandbox operation failed. Messages carry codes, never container output."""


class SandboxUnavailable(SandboxError):
    """No acceptable sandbox: no runtime, runtime not rootless when required, image not allowed."""


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False  # a stream hit the byte cap; the command was stopped
    discarded_bytes: int = 0  # lower bound on the bytes dropped beyond the cap (0 unless truncated)


class Process(Protocol):
    """A long-lived process inside a session (an MCP server). Not thread-safe."""

    def write(self, data: bytes) -> None:
        """Raises SandboxError when the process is gone."""
        ...

    def readline(self, timeout: float) -> bytes | None:
        """The next line (b"" at end of output, at most MAX_LINE_BYTES + 1 bytes), or None on timeout."""
        ...

    def close(self) -> None:
        """Idempotent; never raises."""
        ...


Network = Literal["none", "allowlist", "open", "model-proxy"]


@dataclass(frozen=True)
class EgressSpec:
    """What the egress proxy lets through for `network="allowlist"` (see egress_proxy.Policy)."""

    hosts: tuple[str, ...]
    ports: tuple[int, ...] = (443, 80)
    max_connections: int = 32
    idle_seconds: float = 60.0
    max_bytes: int = 256 * 1024 * 1024


@dataclass(frozen=True)
class ModelRelaySpec:
    """For `network="model-proxy"`: the worker's model proxy, a Unix socket. Its directory is mounted read-only into
    the relay container (and only there); the relay forwards TCP from the run's internal network to the socket."""

    socket_dir: Path
    socket_name: str = "proxy.sock"


class Session(Protocol):
    # For `network="model-proxy"` sessions: the OpenAI-compatible base URL the container reaches the proxy at.
    model_proxy_url: str | None

    def exec(
        self,
        argv: list[str],
        *,
        stdin: bytes | None = None,
        timeout: float,
        cancel: threading.Event | None = None,
        max_bytes: int | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        """Best effort: once `cancel` is set the exec is killed like a timeout and `cancelled` is True.
        Output is read as a stream and kept to `max_bytes` per stream (default MAX_OUTPUT_BYTES); a
        stream passing the cap stops the command and sets `truncated`. `env` is set for this command only; values
        reach the runtime through the worker's environment, never through argv."""
        ...

    def spawn(self, argv: list[str], *, env: dict[str, str]) -> Process:
        """Start a long-lived process with stdin/stdout pipes. `env` values never appear in argv."""
        ...

    def put(self, path: str, data: bytes) -> None: ...

    def get(self, path: str) -> bytes: ...

    def egress_summary(self) -> dict | None:
        """For `allowlist` sessions: {decisions, hosts, bytes} from the proxy's log (hosts only), else
        None. Call before teardown; never raises."""
        ...

    def teardown(self) -> None:
        """Idempotent; never raises. Also removes the proxy and network of an `allowlist` session."""
        ...


class Sandbox(Protocol):
    def provision(
        self,
        profile: SandboxProfile,
        run_id: str,
        *,
        network: Network = "none",
        egress: EgressSpec | None = None,
        model_relay: ModelRelaySpec | None = None,
        readonly_mount: Path | None = None,
    ) -> Session:
        """`network="open"` uses the runtime's default network, unfiltered; callers must have been
        granted it. `network="allowlist"` (needs `egress`) joins the container to a per-run internal
        network whose only way out is an enforced allowlist proxy. `network="model-proxy"` (needs `model_relay`)
        joins it to a per-run internal network whose only way out is a relay to that one address. `readonly_mount`
        is a host directory mounted read-only at /maef."""
        ...

    def info(self) -> dict:
        """{runtime, version, rootless}"""
        ...


def workspace_path(path: str) -> str:
    """Normalised absolute path under /workspace, or ValueError. `..` is rejected outright."""
    if not isinstance(path, str) or not path.startswith("/") or "\0" in path or ".." in path.split("/"):
        raise ValueError("path_outside_workspace")
    norm = posixpath.normpath(path)
    if not norm.startswith(WORKSPACE + "/"):
        raise ValueError("path_outside_workspace")
    return norm


def _cap(data: bytes | None, limit: int = MAX_OUTPUT_BYTES) -> bytes:
    return (data or b"")[:limit]


_CHUNK = 64 * 1024


def run_capped(
    cmd: list[str],
    *,
    stdin: bytes | None,
    timeout: float,
    cancel: threading.Event | None = None,
    max_bytes: int | None = None,
    on_stop: Callable[[], None] | None = None,
    env: Mapping[str, str] | None = None,
) -> ExecResult:
    """Run `cmd`, reading stdout and stderr as streams and keeping at most `max_bytes` of each.

    Memory stays bounded whatever the command prints. When a stream passes the cap, on timeout or on
    cancel, the client is killed and `on_stop` is called (it should kill the command inside the
    container); the captured prefix is returned. `discarded_bytes` is a lower bound.
    """
    limit = MAX_OUTPUT_BYTES if max_bytes is None else max_bytes
    try:
        popen = subprocess.Popen(  # noqa: S603  argv list, no shell; fixed container-runtime binary, no host shell
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=None if env is None else {**os.environ, **env},
        )
    except OSError:
        raise SandboxError("exec_failed") from None
    if popen.stdin is None or popen.stdout is None or popen.stderr is None:  # pragma: no cover
        popen.kill()
        raise SandboxError("exec_failed")
    bufs: list[bytearray] = [bytearray(), bytearray()]
    dropped = [0, 0]
    over = threading.Event()

    def pump(stream: IO[bytes], i: int) -> None:
        try:
            while chunk := os.read(stream.fileno(), _CHUNK):
                room = max(limit - len(bufs[i]), 0)
                bufs[i] += chunk[:room]
                if len(chunk) > room:
                    dropped[i] += len(chunk) - room
                    over.set()
        except (OSError, ValueError):
            pass

    def feed(pipe: IO[bytes]) -> None:
        try:
            if stdin:
                pipe.write(stdin)
            pipe.close()
        except (OSError, ValueError):
            pass

    threads = [
        threading.Thread(target=pump, args=(popen.stdout, 0), daemon=True),
        threading.Thread(target=pump, args=(popen.stderr, 1), daemon=True),
        threading.Thread(target=feed, args=(popen.stdin,), daemon=True),
    ]
    for t in threads:
        t.start()
    deadline = time.monotonic() + max(timeout, 0.1)
    timed_out = cancelled = False
    while popen.poll() is None:
        if cancel is not None and cancel.is_set():
            cancelled = True
        elif time.monotonic() >= deadline:
            timed_out = True
        if cancelled or timed_out or over.is_set():
            break
        over.wait(0.05)
    stopped = popen.poll() is None
    if stopped:
        popen.kill()
        if on_stop is not None:
            on_stop()
        with contextlib.suppress(subprocess.SubprocessError):
            popen.wait(timeout=5)
    for t in threads[:2]:
        t.join(5)
    for f in (popen.stdout, popen.stderr):
        with contextlib.suppress(OSError, ValueError):
            f.close()
    return ExecResult(
        -1 if stopped or popen.returncode is None else popen.returncode,
        bytes(bufs[0]),
        bytes(bufs[1]),
        timed_out=timed_out and not cancelled,
        cancelled=cancelled,
        truncated=any(dropped),
        discarded_bytes=sum(dropped),
    )


class OciCliSandbox:
    def __init__(self, runtime: str, binary: str, env: Mapping[str, str] | None = None):
        if runtime not in RUNTIMES:
            raise ValueError(f"Unsupported OCI runtime: {runtime}")
        self.runtime, self._bin = runtime, binary
        self._env = os.environ if env is None else env
        self._info: dict | None = None

    # -- helpers --
    def _run(
        self, args: list[str], *, timeout: float = _CLI_TIMEOUT, stdin: bytes | None = None
    ) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603  argv list, no shell; fixed container-runtime binary, no host shell
            [self._bin, *args],
            input=stdin,
            capture_output=True,
            timeout=timeout,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            check=False,
        )

    def _out(self, args: list[str]) -> str | None:
        try:
            done = self._run(args)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.decode(errors="replace").strip() if done.returncode == 0 else None

    def usable(self) -> bool:
        """The runtime answers `info` (CLI works and, for docker, the daemon is reachable)."""
        return self._out(["info", "--format", "{{.}}"]) is not None

    def info(self) -> dict:
        if self._info is None:
            version = self._out(["--version"]) or ""
            m = re.search(r"(\d+\.\d+[\w.+-]*)", version)
            if self.runtime == "podman":
                rootless = self._out(["info", "--format", "{{.Host.Security.Rootless}}"]) == "true"
            elif self.runtime == "docker":
                rootless = "rootless" in (self._out(["info", "--format", "{{json .SecurityOptions}}"]) or "")
            else:  # nerdctl over containerd: parse its info; anything unknown counts as rootful (fail closed)
                raw = self._out(["info"]) or ""
                match = re.search(r"Rootless[^a-z]*(true|false)", raw, re.IGNORECASE)
                rootless = bool(match and match.group(1).lower() == "true")
            self._info = {"runtime": self.runtime, "version": m.group(1) if m else "unknown", "rootless": rootless}
        return dict(self._info)

    # -- Sandbox --
    def provision(
        self,
        profile: SandboxProfile,
        run_id: str,
        *,
        network: Network = "none",
        egress: EgressSpec | None = None,
        model_relay: ModelRelaySpec | None = None,
        readonly_mount: Path | None = None,
    ) -> Session:
        if profile.require_rootless and not self.info()["rootless"]:
            raise SandboxUnavailable("runtime_not_rootless")  # fail closed, never downgrade
        if not is_pinned_image(profile.image) and self._env.get(ALLOW_UNPINNED_ENV) != "1":
            raise SandboxUnavailable("unpinned_image")
        if network == "allowlist" and (egress is None or not egress.hosts or not egress.ports):
            raise SandboxUnavailable("egress_not_configured")
        safe = re.sub(r"[^A-Za-z0-9]", "", run_id)[:12] or "run"
        suffix = secrets.token_hex(4)
        name = f"maef-{safe}-{suffix}"
        if network == "model-proxy" and (
            model_relay is None
            or not model_relay.socket_dir.is_absolute()
            or not re.fullmatch(r"[A-Za-z0-9._-]+", model_relay.socket_name)
            or "," in str(model_relay.socket_dir)
        ):
            raise SandboxUnavailable("model_proxy_not_configured")
        proxy = net = relay = model_url = None
        net_args: list[str] = []
        if network == "none":
            net_args = ["--network=none"]
        elif network == "allowlist":
            if egress is None:  # unreachable: rejected above
                raise SandboxUnavailable("egress_not_configured")
            net, proxy = f"maef-egress-{safe}-{suffix}", f"maef-proxy-{safe}-{suffix}"
            try:
                proxy_ip = self._start_egress(net, proxy, run_id, egress)
            except SandboxError:
                self._remove_egress(net, proxy)
                raise
            url = f"http://{proxy_ip}:{egress_proxy.PROXY_PORT}"
            net_args = [
                f"--network={net}",
                "--env",
                "NO_PROXY=",
                "--env",
                "no_proxy=",
                *(
                    x
                    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
                    for x in ("--env", f"{k}={url}")
                ),
            ]
        elif network == "model-proxy":
            if model_relay is None:  # unreachable: rejected above
                raise SandboxUnavailable("model_proxy_not_configured")
            net, relay = f"maef-model-{safe}-{suffix}", f"maef-relay-{safe}-{suffix}"
            try:
                relay_ip = self._start_model_relay(net, relay, run_id, model_relay)
            except SandboxError:
                self._remove_egress(net, relay)
                raise
            model_url = f"http://{relay_ip}:{relay_source.RELAY_PORT}/v1"
            net_args = [f"--network={net}"]
        mount_args = (
            ["--mount", f"type=bind,source={readonly_mount},target={HARNESS_DIR},readonly"]
            if readonly_mount is not None
            else []
        )
        args = [
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "--label",
            f"maef.run={run_id}",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            *net_args,
            *mount_args,
            "--pids-limit",
            str(profile.pids_limit),
            "--memory",
            f"{profile.memory_mb}m",
            "--cpus",
            str(profile.cpus),
            "--user",
            profile.user,
            "--tmpfs",
            f"{WORKSPACE}:rw,size={profile.workspace_mb}m,mode=1777",
            "--tmpfs",
            "/tmp:rw,size=16m,mode=1777",  # noqa: S108  path is inside the container (tmpfs), not a host temp file
            "--entrypoint",
            "sleep",
            profile.image,
            "infinity",
        ]
        try:
            done = self._run(args, timeout=_PROVISION_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            self._rm(name)
            self._remove_egress(net, proxy or relay)
            raise SandboxUnavailable("provision_failed") from None
        if done.returncode != 0:
            self._rm(name)
            self._remove_egress(net, proxy or relay)
            raise SandboxUnavailable("provision_failed")
        return _OciSession(self, name, proxy=proxy, network=net, relay=relay, model_proxy_url=model_url)

    def _start_egress(self, net: str, proxy: str, run_id: str, spec: EgressSpec) -> str:
        """Returns the proxy's IP on the internal network.

        Internal network (no route out) plus a proxy that is on the runtime's default network
        (for DNS and the way out) and on the internal network. The proxy starts on the default network
        because an internal network's DNS does not forward (podman: the network has DNS disabled so the
        proxy keeps the host's resolvers; clients reach the proxy by IP); it accepts clients only from the internal
        network's subnet, so other containers on the default network cannot use it."""
        label = f"maef.run={run_id}"
        default = "podman" if self.runtime == "podman" else "bridge"
        try:
            if (
                self._run(
                    [
                        "network",
                        "create",
                        "--internal",
                        "--label",
                        label,
                        *(["--disable-dns"] if self.runtime == "podman" else []),
                        net,
                    ]
                ).returncode
                != 0
            ):
                raise SandboxUnavailable("egress_network_failed")
            fmt = (
                "{{range .Subnets}}{{.Subnet}} {{end}}"
                if self.runtime == "podman"
                else "{{range .IPAM.Config}}{{.Subnet}} {{end}}"
            )
            subnets = (self._out(["network", "inspect", "--format", fmt, net]) or "").split()
            if not subnets:
                raise SandboxUnavailable("egress_network_failed")
            config = json.dumps(
                {
                    "hosts": list(spec.hosts),
                    "ports": list(spec.ports),
                    "max_connections": spec.max_connections,
                    "idle_seconds": spec.idle_seconds,
                    "max_bytes": spec.max_bytes,
                    "client_cidrs": subnets,
                }
            )
            source = Path(egress_proxy.__file__).read_text(encoding="utf-8")
            done = self._run(
                [
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    proxy,
                    "--label",
                    label,
                    "--network",
                    default,
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--pids-limit",
                    "128",
                    "--memory",
                    "128m",
                    "--cpus",
                    "0.5",
                    "--user",
                    "65534:65534",
                    "--tmpfs",
                    "/tmp:rw,size=8m,mode=1777",  # noqa: S108  path is inside the container (tmpfs), not a host temp file
                    "--env",
                    f"MAEF_EGRESS_CONFIG={config}",
                    "--entrypoint",
                    "python",
                    EGRESS_PROXY_IMAGE,
                    "-u",
                    "-c",
                    source,
                ],
                timeout=_PROVISION_TIMEOUT,
            )
            if done.returncode != 0:
                raise SandboxUnavailable("egress_proxy_failed")
            if self._run(["network", "connect", net, proxy]).returncode != 0:
                raise SandboxUnavailable("egress_proxy_failed")
            deadline = time.monotonic() + 30
            while '"event": "ready"' not in (self._logs(proxy) or ""):
                if time.monotonic() > deadline or self._out(["ps", "-q", "--filter", f"name=^{proxy}$"]) == "":
                    raise SandboxUnavailable("egress_proxy_failed")
                time.sleep(0.2)
            ip = self._out(
                ["inspect", "--format", f'{{{{(index .NetworkSettings.Networks "{net}").IPAddress}}}}', proxy]
            )
            if not ip or not re.fullmatch(r"[0-9a-fA-F:.]+", ip):
                raise SandboxUnavailable("egress_proxy_failed")
            return ip
        except (OSError, subprocess.SubprocessError):
            raise SandboxUnavailable("egress_proxy_failed") from None

    def _relay_user_args(self) -> list[str]:
        """The relay must connect to the worker's socket (mode 0600, in a 0700 directory), so it runs as the worker's
        uid. Rootful runtimes use that uid directly; rootless podman maps it with keep-id; rootless docker maps the
        worker's uid to the container's root."""
        uid, gid = os.getuid(), os.getgid()
        if not self.info()["rootless"]:
            return ["--user", f"{uid}:{gid}"]
        if self.runtime == "podman":
            return ["--userns=keep-id", "--user", f"{uid}:{gid}"]
        return ["--user", "0:0"]

    def _start_model_relay(self, net: str, relay: str, run_id: str, spec: ModelRelaySpec) -> str:
        """Returns the relay's IP on the internal network.

        An internal network with no route out, and the relay on that network alone: its target is the worker's Unix
        socket, whose directory is mounted read-only into the relay (and into no other container). It accepts clients
        only from the internal network's subnet. The host has no TCP listener for this path."""
        label = f"maef.run={run_id}"
        try:
            create = [
                "network",
                "create",
                "--internal",
                "--label",
                label,
                *(["--disable-dns"] if self.runtime == "podman" else []),
                net,
            ]
            if self._run(create).returncode != 0:
                raise SandboxUnavailable("model_network_failed")
            fmt = (
                "{{range .Subnets}}{{.Subnet}} {{end}}"
                if self.runtime == "podman"
                else "{{range .IPAM.Config}}{{.Subnet}} {{end}}"
            )
            subnets = (self._out(["network", "inspect", "--format", fmt, net]) or "").split()
            if not subnets:
                raise SandboxUnavailable("model_network_failed")
            config = json.dumps(
                {
                    "target_unix": f"{RELAY_SOCKET_DIR}/{spec.socket_name}",
                    "client_cidrs": subnets,
                    "port": relay_source.RELAY_PORT,
                }
            )
            source = Path(relay_source.__file__).read_text(encoding="utf-8")
            done = self._run(
                [
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    relay,
                    "--label",
                    label,
                    "--network",
                    net,
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--pids-limit",
                    "64",
                    "--memory",
                    "64m",
                    "--cpus",
                    "0.5",
                    *self._relay_user_args(),
                    "--mount",
                    f"type=bind,source={spec.socket_dir},target={RELAY_SOCKET_DIR},readonly",
                    "--env",
                    f"MAEF_RELAY_CONFIG={config}",
                    "--entrypoint",
                    "python",
                    EGRESS_PROXY_IMAGE,
                    "-u",
                    "-c",
                    source,
                ],
                timeout=_PROVISION_TIMEOUT,
            )
            if done.returncode != 0:
                raise SandboxUnavailable("model_relay_failed")
            deadline = time.monotonic() + 30
            while '"event": "ready"' not in (self._logs(relay) or ""):
                if time.monotonic() > deadline or self._out(["ps", "-q", "--filter", f"name=^{relay}$"]) == "":
                    raise SandboxUnavailable("model_relay_failed")
                time.sleep(0.2)
            ip = self._out(
                ["inspect", "--format", f'{{{{(index .NetworkSettings.Networks "{net}").IPAddress}}}}', relay]
            )
            if not ip or not re.fullmatch(r"[0-9a-fA-F:.]+", ip):
                raise SandboxUnavailable("model_relay_failed")
            return ip
        except (OSError, subprocess.SubprocessError):
            raise SandboxUnavailable("model_relay_failed") from None

    def _logs(self, name: str) -> str | None:
        try:
            done = self._run(["logs", name])
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.decode(errors="replace") if done.returncode == 0 else None

    def _remove_egress(self, net: str | None, proxy: str | None) -> None:
        if proxy:
            self._rm(proxy)
        if net:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                self._run(["network", "rm", "-f", net])

    def _rm(self, name: str) -> None:
        """Remove without a stop grace period. Every MAEF container's PID 1 (`sleep infinity`, the proxy) ignores
        SIGTERM and holds no state worth flushing, so podman's default 10 s wait would only delay teardown.
        `docker rm -f` already kills immediately."""
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self._run(["rm", "-f", "-t", "0", name] if self.runtime == "podman" else ["rm", "-f", name])

    def cleanup_orphans(self) -> int:
        """Remove every container labelled maef.run. Call at worker start; assumes this host's
        containers belong to this worker (two workers on one host would remove each other's)."""
        ids = (self._out(["ps", "-a", "-q", "--filter", "label=maef.run"]) or "").split()
        for cid in ids:
            self._rm(cid)
        nets = (self._out(["network", "ls", "-q", "--filter", "label=maef.run"]) or "").split()
        for net in nets:
            self._remove_egress(net, None)
        return len(ids)


class _OciSession:
    def __init__(
        self,
        sandbox: OciCliSandbox,
        name: str,
        *,
        proxy: str | None = None,
        network: str | None = None,
        relay: str | None = None,
        model_proxy_url: str | None = None,
    ):
        self._sb, self.name, self._down = sandbox, name, False
        self._proxy, self._network, self._relay = proxy, network, relay
        self.model_proxy_url = model_proxy_url
        self._summary: dict | None = None

    def egress_summary(self) -> dict | None:
        if self._proxy is None:
            return None
        if self._summary is None:
            text = self._sb._logs(self._proxy)
            if text is None:
                return None
            self._summary = egress_proxy.summarize_log(text)
        return self._summary

    def exec(
        self,
        argv: list[str],
        *,
        stdin: bytes | None = None,
        timeout: float,
        cancel: threading.Event | None = None,
        max_bytes: int | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        if not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("invalid_argv")
        if cancel is not None and cancel.is_set():
            return ExecResult(-1, b"", b"", cancelled=True)
        # `-e NAME` (no value): the CLI reads the value from its own environment, so it is never in argv or `ps`.
        pass_env = [x for k in (env or {}) for x in ("-e", k)]
        cmd = [self._sb._bin, "exec", "-i", "-w", WORKSPACE, *pass_env, self.name, *argv]
        return run_capped(
            cmd, stdin=stdin, timeout=timeout, cancel=cancel, max_bytes=max_bytes, on_stop=self._kill_all, env=env
        )

    def spawn(self, argv: list[str], *, env: dict[str, str]) -> Process:
        if not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("invalid_argv")
        # `-e NAME` (no value) makes the CLI read the value from its own environment, so secrets
        # never appear in argv or `ps` output.
        cmd = [self._sb._bin, "exec", "-i", "-w", WORKSPACE, *(x for k in env for x in ("-e", k)), self.name, *argv]
        try:
            popen = subprocess.Popen(  # noqa: S603  argv list, no shell; fixed container-runtime binary, no host shell
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={**os.environ, **env}
            )
        except OSError:
            raise SandboxError("spawn_failed") from None
        return _OciProcess(popen)

    def _kill_all(self) -> None:
        # Best effort: killing the CLI client leaves the exec'd process running in the container.
        # `kill -9 -1` reaches every process the user may signal except PID 1 (sleep), which is immune.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self._sb._run(["exec", self.name, "sh", "-c", "kill -9 -1"], timeout=10)

    def put(self, path: str, data: bytes) -> None:
        path = workspace_path(path)
        try:
            done = self._sb._run(
                ["exec", "-i", self.name, "sh", "-c", 'mkdir -p "${1%/*}" && cat > "$1"', "_", path], stdin=data
            )
        except (OSError, subprocess.SubprocessError):
            raise SandboxError("put_failed") from None
        if done.returncode != 0:
            raise SandboxError("put_failed")

    def get(self, path: str) -> bytes:
        path = workspace_path(path)
        try:
            done = self._sb._run(["exec", self.name, "cat", path])
        except (OSError, subprocess.SubprocessError):
            raise SandboxError("get_failed") from None
        if done.returncode != 0:
            raise SandboxError("get_failed")
        if len(done.stdout) > MAX_GET_BYTES:
            raise SandboxError("file_too_large")
        return done.stdout

    def teardown(self) -> None:
        if not self._down:
            self._down = True
            self.egress_summary()  # last chance: the proxy's log goes with its container
            self._sb._rm(self.name)
            self._sb._remove_egress(self._network, self._proxy or self._relay)


class _OciProcess:
    """Pipes of an `exec -i` client. A reader thread feeds a bounded queue so readline can time out
    and a chatty process is held back by the pipe instead of growing memory."""

    def __init__(self, popen: subprocess.Popen):
        # spawn() opens both pipes; a Popen without them cannot be driven
        if popen.stdin is None or popen.stdout is None:
            raise ValueError("process needs stdin and stdout pipes")
        self._p = popen
        self._stdin: IO[bytes] = popen.stdin
        self._stdout: IO[bytes] = popen.stdout
        self._lines: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self._closed = threading.Event()
        threading.Thread(target=self._pump, name="maef-oci-reader", daemon=True).start()

    def _put(self, line: bytes) -> None:
        while not self._closed.is_set():
            try:
                self._lines.put(line, timeout=0.2)
                return
            except queue.Full:
                continue

    def _pump(self) -> None:
        try:
            while not self._closed.is_set():
                line = self._stdout.readline(MAX_LINE_BYTES + 1)
                self._put(line)
                if not line:
                    return
        except (OSError, ValueError):
            self._put(b"")

    def write(self, data: bytes) -> None:
        try:
            self._stdin.write(data)
            self._stdin.flush()
        except (OSError, ValueError):
            raise SandboxError("process_write_failed") from None

    def readline(self, timeout: float) -> bytes | None:
        try:
            return self._lines.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            return None

    def close(self) -> None:
        self._closed.set()
        for stream in (self._stdin, self._stdout):
            with contextlib.suppress(OSError, ValueError):
                stream.close()
        try:
            self._p.terminate()
            self._p.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            with contextlib.suppress(OSError):
                self._p.kill()


def detect_sandbox(preference: tuple[str, ...] = RUNTIMES, env: Mapping[str, str] = os.environ) -> OciCliSandbox | None:
    """First available runtime in `preference`; MAEF_CONTAINER_RUNTIME (podman|docker|nerdctl), or the older
    MAEF_OCI_RUNTIME, forces one."""
    forced = env.get(CONTAINER_RUNTIME_ENV) or env.get(RUNTIME_ENV)
    if forced:
        if forced not in RUNTIMES:
            return None
        preference = (forced,)
    for runtime in preference:
        binary = shutil.which(runtime)
        if binary:
            sandbox = OciCliSandbox(runtime, binary, env)
            if sandbox.usable():  # skips dead shims (e.g. Docker Desktop stubs on a WSL2 PATH)
                return sandbox
    return None


# --- test adapter ---


@dataclass
class FakeSession:
    handler: Callable[[list[str], bytes | None], ExecResult]
    files: dict[str, bytes] = field(default_factory=dict)
    execs: list[list[str]] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)
    torn_down: bool = False
    # Builds the Process for spawn(); tests inject a fake MCP server (see mcp.FakeMcpServer).
    spawn_factory: Callable[[list[str], dict[str, str]], Process] | None = None
    spawned: list[tuple[list[str], dict[str, str]]] = field(default_factory=list)
    # What egress_summary() returns (tests set it); only meaningful for network="allowlist".
    egress: dict | None = None
    # Set by FakeSandbox for network="model-proxy"; `exec_envs` records the env of each exec, `mount` the host
    # directory mounted at /maef (read while the fake session lives, like the files a container would see).
    model_proxy_url: str | None = None
    exec_envs: list[dict[str, str]] = field(default_factory=list)
    mount: Path | None = None

    def egress_summary(self) -> dict | None:
        return self.egress

    def spawn(self, argv: list[str], *, env: dict[str, str]) -> Process:
        self.spawned.append((list(argv), dict(env)))
        if self.spawn_factory is None:
            raise SandboxError("spawn_failed")
        return self.spawn_factory(list(argv), dict(env))

    def exec(
        self,
        argv: list[str],
        *,
        stdin: bytes | None = None,
        timeout: float,
        cancel: threading.Event | None = None,
        max_bytes: int | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        self.execs.append(list(argv))
        self.exec_envs.append(dict(env or {}))
        self.timeouts.append(timeout)
        if cancel is not None and cancel.is_set():
            return ExecResult(-1, b"", b"", cancelled=True)
        result = self.handler(argv, stdin)
        limit = MAX_OUTPUT_BYTES if max_bytes is None else max_bytes
        over = max(len(result.stdout) - limit, 0) + max(len(result.stderr) - limit, 0)
        return ExecResult(
            result.exit_code,
            _cap(result.stdout, limit),
            _cap(result.stderr, limit),
            result.timed_out,
            result.cancelled,
            truncated=result.truncated or over > 0,
            discarded_bytes=result.discarded_bytes + over,
        )

    def put(self, path: str, data: bytes) -> None:
        self.files[workspace_path(path)] = data

    def get(self, path: str) -> bytes:
        try:
            return self.files[workspace_path(path)]
        except KeyError:
            raise SandboxError("get_failed") from None

    def teardown(self) -> None:
        self.torn_down = True


class FakeSandbox:
    def __init__(
        self,
        handler: Callable[[list[str], bytes | None], ExecResult] | None = None,
        *,
        rootless: bool = True,
        fail: str | None = None,
        allow_unpinned: bool = True,
        spawn_factory: Callable[[list[str], dict[str, str]], Process] | None = None,
    ):
        self._handler = handler or (lambda argv, stdin: ExecResult(0, b"", b""))
        self._rootless, self._fail = rootless, fail
        self._spawn_factory, self._allow_unpinned = spawn_factory, allow_unpinned
        self.sessions: list[FakeSession] = []
        # (profile, run_id, network) per provision call, in order; egress specs in `egress_specs`.
        self.provisioned: list[tuple[SandboxProfile, str, str]] = []
        self.egress_specs: list[EgressSpec | None] = []
        self.relays: list[ModelRelaySpec | None] = []

    def provision(
        self,
        profile: SandboxProfile,
        run_id: str,
        *,
        network: Network = "none",
        egress: EgressSpec | None = None,
        model_relay: ModelRelaySpec | None = None,
        readonly_mount: Path | None = None,
    ) -> FakeSession:
        if self._fail:
            raise SandboxUnavailable(self._fail)
        if profile.require_rootless and not self._rootless:
            raise SandboxUnavailable("runtime_not_rootless")
        if not is_pinned_image(profile.image) and not self._allow_unpinned:
            raise SandboxUnavailable("unpinned_image")
        if network == "allowlist" and (egress is None or not egress.hosts):
            raise SandboxUnavailable("egress_not_configured")
        if network == "model-proxy" and model_relay is None:
            raise SandboxUnavailable("model_proxy_not_configured")
        session = FakeSession(self._handler, spawn_factory=self._spawn_factory, mount=readonly_mount)
        if model_relay is not None:
            session.model_proxy_url = f"http://relay.fake:{relay_source.RELAY_PORT}/v1"
        self.relays.append(model_relay)
        self.egress_specs.append(egress)
        self.provisioned.append((profile, run_id, network))
        self.sessions.append(session)
        return session

    def info(self) -> dict:
        return {"runtime": "fake", "version": "0", "rootless": self._rootless}
