"""Running an agent on an external harness (H.2): a container whose only way to the model is the worker's proxy.

The worker provisions the harness container with the agent's sandbox profile (no network but a relay to the model
proxy, read-only root, the profile's limits, user nobody), writes `/maef/run.json` and the skills into a directory it
mounts read-only at `/maef`, and runs the harness entry point inside it. The harness reads `/maef/run.json`, calls the
model at `$OPENAI_BASE_URL` with `$OPENAI_API_KEY` (the run key; it works only while the run is attached), and writes
its results to `/workspace/out/`. Everything the harness sends to the model is accounted by the proxy exactly like the
built-in loop's calls (events, usage, budget, transcript).

Exit-code contract of a harness entry point:

    0       the harness finished its work and wrote its output.     -> succeeded / completed
    1       the harness ran but could not complete the task.        -> failed / harness_failed   (an agent ending)
    other   a crash, bad `run.json` (use 2), a signal (128+n, 137 for an out-of-memory kill), or output past the
            cap.                                                    -> failed / harness_error:<code>  (infrastructure)

Why the split: 1 is the harness telling us the agent did not get the task done, which is a result for the arm, like
a loop that gives up. Anything else says the harness itself broke, which says nothing about the agent, so it is kept
out of the score and may be retried. These apply only when the model proxy did not already decide how the run ends:

    1. the user cancelled (cancel flag or a refused call)   -> cancelled / cancelled_by_user
    2. the proxy refused or failed a call (budget spent, provider error, provider mismatch, setting rejected): the
       reason the built-in loop would have ended with. The container is stopped at once, as the loop stops.
    3. the run's duration ran out (the container is killed)  -> failed / duration_exhausted
    4. otherwise the exit code, as above.

Never in logs, events, the manifest or `run.json`: the run key, the model credential, prompts and replies. The key
reaches the container only as an environment variable of the entry-point process (not of the container, so it is not
in `inspect`), through the worker's environment, never through argv.
"""

import json
import posixpath
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from .artifacts import ArtifactRef
from .guard import BudgetGuard
from .harness import (
    PreparedRun,
    RunSink,
    _collect_outputs,
    _record_manifest,
    _store_transcript,
    first_turn,
    output_cap,
    settle_run,
)
from .harnesses import HarnessEntry
from .manifest import request_settings
from .model_call import ModelAccountant, SinkFailure
from .proxy import ProxyRegistry, ProxyServer, ProxySession, make_proxy_app, serve_proxy_unix
from .sandbox import HARNESS_DIR, ModelRelaySpec, SandboxError, Session
from .tools import builtin_specs, effective_tool_limits

RUN_JSON_VERSION = "1"
RUN_JSON_NAME = "run.json"
SOCKET_NAME = "proxy.sock"
SKILLS_DIR = f"{HARNESS_DIR}/skills"
OUTPUT_DIR = "/workspace/out"
# A harness that prints more than this to stdout or stderr is stopped (its output is discarded, never logged).
MAX_HARNESS_OUTPUT_BYTES = 8 * 1024 * 1024
POLL_SECONDS = 0.1

Status = Literal["succeeded", "failed", "cancelled"]


MCP_ENV = "MAEF_MCP_SERVERS"
MCP_TRANSPORT = "streamable-http"


def mcp_endpoints(model_proxy_url: str, server_ids: Sequence[str]) -> list[dict[str, str]]:
    """Where the harness reaches each MCP server of the run: the worker's mediating endpoint behind the same relay as
    the model (`<relay>/mcp/<id>`, the run key as Bearer token). The harness gets this as JSON in `MAEF_MCP_SERVERS`."""
    base = model_proxy_url.rstrip("/").removesuffix("/v1")
    return [{"id": i, "transport": MCP_TRANSPORT, "url": f"{base}/mcp/{i}"} for i in server_ids]


def build_run_json(
    run: PreparedRun, tool_specs: list, mcp_tools: Mapping[str, Sequence[str]] | None = None
) -> dict[str, Any]:
    """The `/maef/run.json` document for a run. Pure: it takes no key and no credential, so it cannot carry one.
    `model_settings` is for information only; the proxy applies the agent's settings whatever the harness sends.
    `mcp_servers` lists the run's MCP servers and the tools each offers (names as the built-in loop shows them); the
    URLs are known only once the container exists and arrive in `MAEF_MCP_SERVERS`."""
    pinned = run.pinned
    runtime = pinned.agent.runtime
    exec_timeout, max_result_bytes = effective_tool_limits(runtime.tool_limits)
    return {
        "schema_version": RUN_JSON_VERSION,
        "run_id": run.run_id,
        "instruction": run.instruction,
        "system_prompt": first_turn(pinned, run.instruction)[0],
        "skills": [f"{SKILLS_DIR}/{path}" for path in pinned.agent.skills],
        "tools": [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tool_specs],
        "model_settings": {
            name: {"status": r.status, "value": r.value, "wire_name": r.wire_name}
            for name, r in request_settings(pinned).items()
        },
        "harness_options": dict(runtime.harness_options),
        "limits": {
            "max_tokens": run.budget.max_tokens,
            "max_duration_seconds": run.budget.max_duration_seconds,
            "max_turns": run.budget.max_turns,
            "max_output_tokens": output_cap(pinned),
            "exec_timeout_seconds": exec_timeout,
            "max_tool_result_bytes": max_result_bytes,
        },
        "mcp_servers": [
            {"id": server, "transport": MCP_TRANSPORT, "tools": list(names)}
            for server, names in (mcp_tools or {}).items()
        ],
        "output_dir": OUTPUT_DIR,
    }


def _skill_target(root: Path, path: str) -> Path:
    norm = posixpath.normpath(path)
    if not path or path.startswith("/") or "\0" in path or norm.startswith("..") or norm != path:
        raise ValueError("skill_path_invalid")
    return root / "skills" / norm


def stage_run_files(run: PreparedRun, document: dict[str, Any]) -> Path:
    """A new temporary directory holding `run.json` and the skill files, readable by any user (the container runs as
    nobody) and meant to be mounted read-only at /maef. The caller removes it."""
    root = Path(tempfile.mkdtemp(prefix="maef-harness-"))
    try:
        root.chmod(0o755)
        (root / RUN_JSON_NAME).write_text(json.dumps(document, indent=2, sort_keys=True), encoding="utf-8")
        (root / RUN_JSON_NAME).chmod(0o644)
        for path in run.pinned.agent.skills:
            target = _skill_target(root, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(run.pinned.files[path])
        for item in sorted((root / "skills").rglob("*")) if (root / "skills").exists() else []:
            item.chmod(0o755 if item.is_dir() else 0o644)
        if (root / "skills").exists():
            (root / "skills").chmod(0o755)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return root


def harness_ending(
    exit_code: int,
    *,
    timed_out: bool,
    stopped: bool,
    truncated: bool,
    cancel_requested: bool,
    proxy_ended: tuple[Status, str] | None,
) -> tuple[Status, str]:
    """(status, terminal reason) of an external harness run; the order of the rules is in the module docstring.
    `stopped` is a kill requested by the worker (cancel, or a proxy refusal)."""
    if cancel_requested:
        return "cancelled", "cancelled_by_user"
    if proxy_ended is not None:
        return proxy_ended
    if timed_out:
        return "failed", "duration_exhausted"
    if truncated:
        return "failed", "harness_error:output_limit"
    if stopped or exit_code < 0:
        return "failed", "harness_error:killed"
    if exit_code == 0:
        return "succeeded", "completed"
    if exit_code == 1:
        return "failed", "harness_failed"
    return "failed", f"harness_error:{exit_code}"


class _TrackedSink:
    """Remembers that the sink gave up (SinkFailure from a proxy thread), so the run can stop the container instead of
    letting it run to the deadline against a lease the worker no longer holds."""

    def __init__(self, inner: RunSink):
        self._inner, self.lost = inner, threading.Event()

    def _guard(self, call: Callable[[], Any]) -> Any:
        try:
            return call()
        except SinkFailure:
            self.lost.set()
            raise

    def append(self, type: str, payload: dict | None = None, *, status: str | None = None) -> None:
        self._guard(lambda: self._inner.append(type, payload, status=status))

    def upload(self, name: str, mime: str, data: bytes) -> ArtifactRef:
        return self._guard(lambda: self._inner.upload(name, mime, data))

    def complete(self, *, tokens_used: int, status: str, terminal_reason: str) -> None:
        self._guard(
            lambda: self._inner.complete(tokens_used=tokens_used, status=status, terminal_reason=terminal_reason)
        )


def run_external_harness(
    sink: RunSink,
    run: PreparedRun,
    entry: HarnessEntry,
    session: Session,
    proxy: ProxySession,
    tool_specs: list,
    clock=time.monotonic,
    *,
    server_of: Callable[[str], str | None] | None = None,
    mcp_servers: Sequence[str] = (),
) -> None:
    """Run one prepared run on the harness container `session` to a terminal state, like `harness.execute` does for
    the built-in loop. `proxy` is the run's session on the model proxy; its key is revoked before this returns,
    whatever happens. Only SinkFailure escapes (the run was abandoned). `tool_specs` are the tools the manifest
    records and `server_of` names the MCP server of one of them; `mcp_servers` are the ids the harness is told to reach
    (H.5)."""
    sink = _TrackedSink(sink)
    pinned, profile = run.pinned, run.pinned.profile
    settings = pinned.agent.runtime.model
    guard = BudgetGuard(run.budget, run.reserved_tokens, profile.max_output_tokens, clock, run.cancelled)
    artifacts: list[ArtifactRef] = []
    status: Status = "failed"
    reason = "internal_error"
    started = clock()
    records: list[dict] = []
    if run.record_transcript:
        system, _ = first_turn(pinned, run.instruction)
        records += [{"type": "system", "text": system}, {"type": "user", "text": run.instruction}]
    acct = ModelAccountant(
        sink,
        profile,
        settings,
        guard,
        output_cap(pinned),
        clock,
        run.record_transcript,
        records,
        elapsed=lambda: round(clock() - started, 3),
    )
    proxy.attach(acct)
    detached = False
    try:
        sink.append("run.started", status="running")
        if not _record_manifest(sink, run, tool_specs, server_of or (lambda name: None), artifacts):
            status, reason = "failed", "artifact_error"
        else:
            sink.append(
                "harness.started",
                {"harness": entry.name, "framework": entry.framework, "framework_version": entry.framework_version},
            )
            status, reason, exited = _exec_harness(sink, run, entry, session, proxy, acct, guard, mcp_servers)
            proxy.detach()  # the key stops working and any call in flight is finished and accounted
            detached = True
            sink.append("harness.exited", exited)
    except SinkFailure:
        raise
    except SandboxError:
        status, reason = "failed", "sandbox_error"
    except Exception as exc:  # noqa: BLE001  # class name only; messages may echo prompts
        sink.append("run.internal_error", {"code": type(exc).__name__})
        status, reason = "failed", "internal_error"
    finally:
        if not detached:
            proxy.detach()

    if run.outputs is not None and _collect_outputs(sink, run.outputs, artifacts) and status == "succeeded":
        status, reason = "failed", "artifact_error"
    output = next((a for a in artifacts if a.name == "output.md"), None)
    if output is not None:
        sink.append("run.output", output.model_dump())
    if run.record_transcript:
        records.append({"type": "end", "t": acct.elapsed(), "status": status, "terminal_reason": reason})
        _store_transcript(sink, records, artifacts)
    settle_run(sink, run, acct, guard, settings, status, reason, artifacts)


def _exec_harness(
    sink: _TrackedSink,
    run: PreparedRun,
    entry: HarnessEntry,
    session: Session,
    proxy: ProxySession,
    acct: ModelAccountant,
    guard: BudgetGuard,
    mcp_servers: Sequence[str] = (),
) -> tuple[Status, str, dict]:
    """Run the entry point to its end, a deadline, a cancel or a proxy refusal. Returns (status, reason, the
    `harness.exited` payload)."""
    url = getattr(session, "model_proxy_url", None)
    if not url:
        raise SandboxError("model_proxy_unreachable")
    environment = {
        "OPENAI_BASE_URL": url,
        "OPENAI_API_KEY": proxy.key,
        "MAEF_RUN_JSON": f"{HARNESS_DIR}/{RUN_JSON_NAME}",
    }
    if mcp_servers:
        environment[MCP_ENV] = json.dumps(mcp_endpoints(url, mcp_servers))
    stop, done = threading.Event(), threading.Event()

    def watch() -> None:
        # Stop the container once the run is over: cancelled, a call refused or failed, or the sink is gone.
        while not done.wait(POLL_SECONDS):
            if (run.cancelled is not None and run.cancelled()) or acct.ended is not None or sink.lost.is_set():
                stop.set()
                return

    watcher = threading.Thread(target=watch, name="maef-harness-watch", daemon=True)
    watcher.start()
    began = time.monotonic()
    try:
        result = session.exec(
            list(entry.command),
            timeout=max(guard.remaining_seconds(), 0.1),
            cancel=stop,
            max_bytes=MAX_HARNESS_OUTPUT_BYTES,
            env=environment,
        )
    finally:
        done.set()
        watcher.join(2)
    cancel_requested = bool(run.cancelled is not None and run.cancelled())
    status, reason = harness_ending(
        result.exit_code,
        timed_out=result.timed_out,
        stopped=result.cancelled,
        truncated=result.truncated,
        cancel_requested=cancel_requested,
        proxy_ended=acct.ended,
    )
    exited = {
        "exit_code": result.exit_code,
        "duration_s": round(time.monotonic() - began, 3),
        "timed_out": result.timed_out,
        "killed": result.cancelled,
        "output_truncated": result.truncated,
    }
    return status, reason, exited


class ModelProxyHost:
    """The worker's one model proxy, served on a Unix socket in a directory only the worker's uid can enter (mode
    0700, the socket 0600) and removed by `stop()`. Started on first use and shared by the worker's runs; each run has
    its own key in the registry. There is no TCP listener: the relay container mounts the directory read-only."""

    def __init__(self, serve: Callable[[Any, str], ProxyServer] = serve_proxy_unix):
        self.registry = ProxyRegistry()
        self._serve, self._server, self._dir, self._lock = serve, None, None, threading.Lock()

    def ensure(self) -> ModelRelaySpec:
        """The relay spec for the socket, starting the proxy if needed. OSError if the socket cannot be created."""
        with self._lock:
            if self._server is None:
                directory = Path(tempfile.mkdtemp(prefix="maef-proxy-"))
                try:
                    directory.chmod(0o700)
                    self._server = self._serve(make_proxy_app(self.registry), str(directory / SOCKET_NAME))
                except BaseException:
                    shutil.rmtree(directory, ignore_errors=True)
                    raise
                self._dir = directory
            if self._dir is None:  # unreachable: set together with the server
                raise OSError("proxy socket directory missing")
            return ModelRelaySpec(self._dir, SOCKET_NAME)

    def stop(self) -> None:
        with self._lock:
            if self._server is not None:
                self._server.stop()
                self._server = None
            if self._dir is not None:
                shutil.rmtree(self._dir, ignore_errors=True)
                self._dir = None


def builtin_tool_specs(run: PreparedRun) -> list:
    """The grants as the built-in loop would offer them (names, descriptions, schemas), for run.json and the
    manifest. No session: nothing here executes a tool."""
    return builtin_specs(run.pinned.agent.tools)
