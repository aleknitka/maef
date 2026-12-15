"""MaefClient: one typed-by-convention client over the public run API, shared by the CLI and the MCP gateway.

Interface: `MaefClient(transport)` plus the methods below. Callers never see HTTP, SSE framing, reconnection or
error-body parsing. The seam is `Transport` (two methods); `HttpTransport` is the production adapter and
`AsgiTransport` drives an in-process FastAPI app for tests. Error text never includes more than the API's own
`detail` message (truncated), so prompts or keys echoed in other bodies cannot leak.
"""

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from ipaddress import ip_address
from typing import Protocol
from urllib.parse import quote, urlencode, urlparse

from .adapters.http import opener
from .egress import EgressDenied, EgressPolicy

DEFAULT_URL = "http://127.0.0.1:8765"
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
TERMINAL_EVENTS = ("task.succeeded", "task.failed", "task.cancelled")
RESULT_NAME = "output.md"
ANSWERS_NAME = "answers.json"
_MAX_MESSAGE = 300
AUTH_HINT = "Set MAEF_API_TOKEN (create one with `maef admin token create`)."
_MAX_RECONNECTS = 3


def _query(filters: dict) -> str:
    pairs = {k: str(v) for k, v in filters.items() if v is not None}
    return "?" + urlencode(pairs) if pairs else ""


class MaefClientError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message

    def __str__(self) -> str:
        return f"{self.message} (HTTP {self.status}, {self.code})" if self.status else f"{self.message} ({self.code})"


def error_from_response(status: int, body: bytes) -> MaefClientError:
    """Build an error from the API's JSON `detail` only; anything else in the body is dropped."""
    code, message = "http_error", "Request failed."
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError, UnicodeDecodeError):
        detail = None
    if isinstance(detail, str):
        message = detail
    elif isinstance(detail, dict):
        code = str(detail.get("code") or code)
        message = str(detail.get("message") or message)
    elif isinstance(detail, list):
        code, message = "invalid_request", "The request was rejected as invalid."
    if status in (401, 403):
        message = f"{message[: _MAX_MESSAGE - len(AUTH_HINT) - 1]} {AUTH_HINT}"
    return MaefClientError(status, code, message[:_MAX_MESSAGE])


class Transport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        headers: dict | None = None,
        data: bytes | None = None,
    ) -> tuple[int, dict, bytes]:
        """`data` is a raw text body (used only by draft_write); `json` and `data` are exclusive."""
        ...

    def stream(self, path: str, headers: dict | None = None) -> Iterator[bytes]:
        """Yield response lines (without the trailing newline). Raises MaefClientError on a non-2xx status.
        May end at any time (timeout, server close); the caller reconnects."""
        ...


def _bearer(token: str | None) -> dict:
    token = token if token is not None else os.environ.get("MAEF_API_TOKEN")
    token = token.strip() if token else token  # the server accepts exactly `Bearer <token>`
    return {"Authorization": f"Bearer {token}"} if token else {}


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class HttpTransport:
    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = 30.0,
        *,
        allow_private: bool = False,
        policy: EgressPolicy | None = None,
        token: str | None = None,
    ):
        self._auth = _bearer(token)
        self.base_url = (base_url or os.environ.get("MAEF_API_URL") or DEFAULT_URL).rstrip("/")
        parsed = urlparse(self.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise MaefClientError(0, "bad_url", "MAEF_API_URL must be an http(s) URL.")
        self.timeout, self.allow_private = timeout, allow_private
        self._loopback = _is_loopback(parsed.hostname)
        self._policy = policy or EgressPolicy()

    def _open(self, req: urllib.request.Request, timeout: float):
        try:
            self._policy.check(req.full_url, allow_loopback=self._loopback, allow_private=self.allow_private)
        except EgressDenied as exc:
            raise MaefClientError(0, "egress_denied", str(exc)) from None
        return opener.open(req, timeout=timeout)  # scheme validated in __init__

    def request(self, method, path, *, json=None, headers=None, data=None):
        hdrs = {**self._auth, **(headers or {})}
        if data is not None:
            hdrs["Content-Type"] = "text/plain; charset=utf-8"
        elif json is not None:
            data = _dumps(json)
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=hdrs)  # noqa: S310  base_url is operator-configured, not user input
        try:
            with self._open(req, self.timeout) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, dict(exc.headers), exc.read()
            finally:
                exc.close()
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            raise MaefClientError(0, "connection_error", "Cannot reach the MAEF API.") from None

    def stream(self, path, headers=None):
        hdrs = {"Accept": "text/event-stream", **self._auth, **(headers or {})}
        req = urllib.request.Request(self.base_url + path, method="GET", headers=hdrs)  # noqa: S310  base_url is operator-configured, not user input
        try:
            resp = self._open(req, min(self.timeout, 5.0))  # short reads keep wait() deadlines honest
        except urllib.error.HTTPError as exc:
            body = exc.read()
            exc.close()
            raise error_from_response(exc.code, body) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            raise MaefClientError(0, "connection_error", "Cannot reach the MAEF API.") from None
        with resp:
            try:
                for line in resp:
                    yield line.rstrip(b"\r\n")
            except (TimeoutError, ConnectionError, OSError):
                return  # a quiet or dropped stream is not an error; the caller resumes from its cursor


def _dumps(value) -> bytes:
    return json.dumps(value).encode()


class AsgiTransport:
    """In-process transport over fastapi.testclient (imported lazily: tests only)."""

    def __init__(self, app, token: str | None = None):
        from fastapi.testclient import TestClient

        self._client = TestClient(app)
        self._auth = _bearer(token)

    def request(self, method, path, *, json=None, headers=None, data=None):
        headers = {**self._auth, **(headers or {})}
        if data is not None:
            headers = {"Content-Type": "text/plain; charset=utf-8", **headers}
        resp = self._client.request(method, path, json=json, headers=headers, content=data)
        return resp.status_code, dict(resp.headers), resp.content

    def stream(self, path, headers=None):
        with self._client.stream("GET", path, headers={**self._auth, **(headers or {})}) as resp:
            if resp.status_code >= 300:
                resp.read()
                raise error_from_response(resp.status_code, resp.content)
            for line in resp.iter_lines():
                yield line.encode() if isinstance(line, str) else line


class MaefClient:
    def __init__(self, transport: Transport):
        self._t = transport

    # -- plain JSON calls --
    def _call(self, method: str, path: str, body: dict | None = None):
        status, _, data = self._t.request(method, path, json=body)
        if status >= 300:
            raise error_from_response(status, data)
        try:
            return json.loads(data) if data else None
        except ValueError:
            raise MaefClientError(status, "bad_response", "The API returned a non-JSON response.") from None

    @staticmethod
    def _run_body(agent_id: str, instruction: str, budget: dict | None, overrides: dict | None = None) -> dict:
        body = {"agent_id": agent_id, "instruction": instruction}
        if budget:
            body["budget"] = budget
        if overrides is not None:
            body["overrides"] = overrides
        return body

    def list_agents(self) -> list[dict]:
        return self._call("GET", "/api/v1/agents")

    def preview(
        self,
        agent_id: str,
        instruction: str,
        budget: dict | None = None,
        overrides: dict | None = None,
        agent_revision: str | None = None,
    ) -> dict:
        body = self._run_body(agent_id, instruction, budget, overrides)
        if agent_revision:
            body["agent_revision"] = agent_revision
        return self._call("POST", "/api/v1/runs/preview", body)

    def submit(
        self,
        agent_id: str,
        instruction: str,
        budget: dict | None = None,
        agent_revision: str | None = None,
        experiment: dict | None = None,
        overrides: dict | None = None,
        no_lock: bool = False,
    ) -> dict:
        """-> {"run_id", "status"}. `agent_revision` (commit sha, branch or tag) runs the committed definition;
        `experiment` is a slot ({experiment_id, arm, seed, noise, repeat}) for the run to fill;
        `overrides` is an inline variant overlay (JSON of an experiment arm's `overrides`)."""
        body = self._run_body(agent_id, instruction, budget, overrides)
        if agent_revision:
            body["agent_revision"] = agent_revision
        if experiment:
            body["experiment"] = experiment
        if no_lock:
            body["no_lock"] = True
        return self._call("POST", "/api/v1/runs", body)

    def schema(self, name: str) -> dict:
        return self._call("GET", f"/api/v1/schemas/{quote(name, safe='')}")

    # -- experiments (reads need `read`, writes `experiments:write`) --
    @staticmethod
    def _exp(experiment_id: str, tail: str = "") -> str:
        return f"/api/v1/experiments/{quote(experiment_id, safe='')}{tail}"

    def experiment_create(
        self,
        spec_yaml: str,
        git_rev: str | None = None,
        shuffle_seed: int | None = None,
        test_split_why: str | None = None,
        no_lock: bool = False,
    ) -> dict:
        body: dict = {"spec_yaml": spec_yaml}
        if no_lock:
            body["no_lock"] = True
        if test_split_why is not None:
            body.update(use_test_split=True, test_split_why=test_split_why)
        if git_rev is not None:
            body["git_rev"] = git_rev
        if shuffle_seed is not None:
            body["shuffle_seed"] = shuffle_seed
        return self._call("POST", "/api/v1/experiments", body)

    def experiment_list(self, **filters) -> list[dict]:
        """Experiments, newest first. Filters (agent, model, family, metric, since, until, limit, offset) left as
        None are not sent."""
        return self._call("GET", "/api/v1/experiments" + _query(filters))

    def experiment_get(self, experiment_id: str) -> dict:
        """The record plus slots, spend, progress and eta_seconds."""
        return self._call("GET", self._exp(experiment_id))

    def experiment_spec(self, experiment_id: str) -> str:
        status, _, data = self._t.request("GET", self._exp(experiment_id, "/spec"))
        if status >= 300:
            raise error_from_response(status, data)
        return data.decode("utf-8")

    def experiment_set_status(self, experiment_id: str, status: str, reason: str | None = None) -> dict:
        body = {"status": status, **({"reason": reason} if reason is not None else {})}
        return self._call("POST", self._exp(experiment_id, "/status"), body)

    def experiment_stop(self, experiment_id: str, reason: str | None = None) -> dict:
        return self._call("POST", self._exp(experiment_id, "/stop"), {"reason": reason} if reason else {})

    def experiment_add_attempt(self, slot: dict) -> dict:
        return self._call("POST", self._exp(slot["experiment_id"], "/slots/attempt"), slot)

    def experiment_abandon(self, slot: dict) -> dict:
        return self._call("POST", self._exp(slot["experiment_id"], "/slots/abandon"), slot)

    def experiment_set_ceiling(self, experiment_id: str, ceiling_usd: float | None) -> dict:
        return self._call("POST", self._exp(experiment_id, "/ceiling"), {"ceiling_usd": ceiling_usd})

    def experiment_arms(self, experiment_id: str) -> dict[str, dict]:
        return self._call("GET", self._exp(experiment_id, "/arms"))

    def experiment_spend(self, experiment_id: str) -> dict:
        return self._call("GET", self._exp(experiment_id, "/spend"))

    def experiment_scores(self, experiment_id: str, run_id: str, scores: dict[str, float], source: str) -> dict:
        return self._call(
            "POST", self._exp(experiment_id, "/scores"), {"run_id": run_id, "scores": scores, "source": source}
        )

    def run_grade(self, run_id: str, grader: str, result: dict) -> list[dict]:
        """Store a grader's raw result for a run; the server rescores the run and returns its scores."""
        return self._call("POST", f"/api/v1/runs/{quote(run_id, safe='')}/grades", {"grader": grader, "result": result})

    def run_judge(self, run_id: str, force: bool = False) -> dict:
        """Ask the server to judge a finished run with its own credentials and store the `bench` grade. The request
        carries no input: the server uses its stored suite, seed, noise and answer. Returns `{grader, result, error,
        scores}`."""
        return self._call("POST", f"/api/v1/runs/{quote(run_id, safe='')}/judge" + ("?force=true" if force else ""))

    def run_scores(self, run_id: str, all_versions: bool = False) -> list[dict]:
        return self._call(
            "GET", f"/api/v1/runs/{quote(run_id, safe='')}/scores" + ("?all_versions=true" if all_versions else "")
        )

    def rescore(
        self, *, run_id: str | None = None, experiment_id: str | None = None, metrics: list[str] | None = None
    ) -> dict:
        body = {k: v for k, v in (("run_id", run_id), ("experiment_id", experiment_id), ("metrics", metrics)) if v}
        return self._call("POST", "/api/v1/scoring/rescore", body)

    def experiment_report(self, experiment_id: str) -> dict:
        return self._call("GET", self._exp(experiment_id, "/report"))

    def experiment_report_markdown(self, experiment_id: str) -> str:
        status, _, data = self._t.request("GET", self._exp(experiment_id, "/report?format=md"))
        if status >= 300:
            raise error_from_response(status, data)
        return data.decode("utf-8")

    def experiment_results(self, experiment_id: str) -> dict:
        """The experiment's runs as a table: {"columns": [...], "rows": [{column: value}, ...]}."""
        return self._call("GET", self._exp(experiment_id, "/results"))

    def experiment_export(
        self,
        experiment_id: str,
        *,
        allow_running: bool = False,
        redact: bool = False,
        author_name: str | None = None,
        author_orcid: str | None = None,
        author_affiliation: str | None = None,
        license: str | None = None,
    ) -> bytes:
        """The experiment's export bundle: the bytes of a deterministic `.tar.gz`."""
        params = [(k, "true") for k, v in (("allow_running", allow_running), ("redact", redact)) if v]
        params += [
            (k, v)
            for k, v in (
                ("author_name", author_name),
                ("author_orcid", author_orcid),
                ("author_affiliation", author_affiliation),
                ("license", license),
            )
            if v
        ]
        query = urlencode(params)
        status, _, data = self._t.request("GET", self._exp(experiment_id, "/export" + (f"?{query}" if query else "")))
        if status >= 300:
            raise error_from_response(status, data)
        return data

    def experiment_attribution_table(self, experiment_id: str, metric: str) -> dict:
        return self._call("GET", self._exp(experiment_id, f"/attribution-table?metric={quote(metric, safe='')}"))

    def experiment_reports(self, experiment_id: str) -> list[dict]:
        return self._call("GET", self._exp(experiment_id, "/reports"))

    # -- drafts (server needs MAEF_AUTHORING_ENABLED=1) --
    def draft_create(self, agent_id: str | None = None, new_agent_id: str | None = None) -> dict:
        body = {k: v for k, v in (("agent_id", agent_id), ("new_agent_id", new_agent_id)) if v}
        return self._call("POST", "/api/v1/drafts", body)

    def draft_list(self) -> list[dict]:
        return self._call("GET", "/api/v1/drafts")

    def draft_write(self, draft_id: str, path: str, content: str) -> dict:
        """Replace one file (repo-relative, under agents/<agent>/) with `content`."""
        url = f"/api/v1/drafts/{quote(draft_id, safe='')}/files/{quote(path, safe='/')}"
        status, _, data = self._t.request("PUT", url, data=content.encode("utf-8"))
        if status >= 300:
            raise error_from_response(status, data)
        return json.loads(data)

    def draft_review(self, draft_id: str) -> dict:
        return self._call("GET", f"/api/v1/drafts/{quote(draft_id, safe='')}/review")

    def draft_publish(self, draft_id: str, message: str) -> dict:
        """-> {"draft_id", "revision"}: the commit sha, runnable with `submit(..., agent_revision=sha)`."""
        return self._call("POST", f"/api/v1/drafts/{quote(draft_id, safe='')}/publish", {"message": message})

    def draft_discard(self, draft_id: str) -> dict:
        return self._call("DELETE", f"/api/v1/drafts/{quote(draft_id, safe='')}")

    def decide(self, profile_id: str, state, questions: dict, max_tokens: int | None = None) -> dict:
        """Queue a decision run -> {"run_id", "status"}. `questions` maps name -> {type, instructions, criteria?}."""
        body = {"profile_id": profile_id, "state": state, "questions": questions}
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        return self._call("POST", "/api/v1/decisions", body)

    def answers(self, run_id: str) -> dict | None:
        """The finished decision's `{"answers": {name: {type, value, ...}}}`, or None when there is none."""
        for ref in self.artifacts(run_id):
            if ref.get("name") == ANSWERS_NAME:
                try:
                    return json.loads(self.download(ref["digest"]))
                except ValueError:
                    raise MaefClientError(0, "bad_response", "The answers artifact is not valid JSON.") from None
        return None

    def get_run(self, run_id: str) -> dict:
        return self._call("GET", f"/api/v1/runs/{quote(run_id, safe='')}")

    def list_runs(self, **filters) -> list[dict]:
        """Runs, newest first. Filters (agent, model, family, metric, since, until, arm, ending, experiment, limit,
        offset) left as None are not sent."""
        return self._call("GET", "/api/v1/runs" + _query(filters))

    def cancel(self, run_id: str) -> dict:
        return self._call("POST", f"/api/v1/runs/{quote(run_id, safe='')}/cancel")

    def artifacts(self, run_id: str) -> list[dict]:
        return self._call("GET", f"/api/v1/runs/{quote(run_id, safe='')}/artifacts")

    def download(self, digest: str) -> bytes:
        status, _, data = self._t.request("GET", f"/api/v1/artifacts/{quote(digest, safe='')}")
        if status >= 300:
            raise error_from_response(status, data)
        return data

    # -- events --
    def events(self, run_id: str, after: int = 0, *, deadline: float | None = None) -> Iterator[dict]:
        """Yield event dicts ({"seq","type","ts","payload"}) in order until the terminal event. Reconnects with
        Last-Event-ID from the last seen seq. Stops early (without error) once `deadline` (time.monotonic) passes."""
        cursor, failures = after, 0
        path = f"/api/v1/runs/{quote(run_id, safe='')}/events"
        while True:
            headers = {"Last-Event-ID": str(cursor)} if cursor else None
            progressed = False
            try:
                for frame in _frames(self._t.stream(path, headers)):
                    if frame is not None:
                        seq = frame.get("seq")
                        if isinstance(seq, int) and seq <= cursor:
                            continue
                        if isinstance(seq, int):
                            cursor = seq
                        progressed = True
                        yield frame
                        if frame.get("type") in TERMINAL_EVENTS:
                            return
                    if deadline is not None and time.monotonic() >= deadline:
                        return
                failures = 0
            except MaefClientError as exc:
                if exc.status != 0:
                    raise
                failures += 1
                if failures > _MAX_RECONNECTS:
                    raise
                time.sleep(min(failures, 3) * 0.5)
            if deadline is not None and time.monotonic() >= deadline:
                return
            if not progressed and self.get_run(run_id)["status"] in TERMINAL_STATUSES and failures == 0:
                return  # stream closed on an already-finished run with nothing newer than the cursor
            if not progressed:
                time.sleep(0.2)

    def wait(self, run_id: str, timeout_seconds: float, on_event: Callable[[dict], None] | None = None) -> dict:
        """Follow events until terminal or timeout, then return the run as `get_run` sees it."""
        deadline = time.monotonic() + max(timeout_seconds, 0)
        if timeout_seconds > 0:
            for event in self.events(run_id, deadline=deadline):
                if on_event:
                    on_event(event)
                if time.monotonic() >= deadline:
                    break
        return self.get_run(run_id)

    def result_text(self, run_id: str) -> str | None:
        for ref in self.artifacts(run_id):
            if ref.get("name") == RESULT_NAME:
                return self.download(ref["digest"]).decode("utf-8", errors="replace")
        return None


def _frames(lines: Iterator[bytes]) -> Iterator[dict | None]:
    """Parse SSE lines into event dicts. Yields None for keepalive comments (so callers can check deadlines)."""
    fields: dict[str, list[str]] = {}
    for raw in lines:
        line = raw.decode("utf-8", errors="replace")
        if line == "":
            if "data" in fields:
                event = _decode("\n".join(fields["data"]), fields)
                if event is not None:
                    yield event
            fields = {}
        elif line.startswith(":"):
            yield None
        else:
            name, _, value = line.partition(":")
            fields.setdefault(name, []).append(value.removeprefix(" "))


def _decode(data: str, fields: dict[str, list[str]]) -> dict | None:
    try:
        event = json.loads(data)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    if "seq" not in event and fields.get("id", [""])[-1].isdigit():
        event["seq"] = int(fields["id"][-1])
    if "type" not in event and "event" in fields:
        event["type"] = fields["event"][-1]
    return event
