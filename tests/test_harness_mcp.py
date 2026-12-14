"""MCP servers for external harnesses (H.5), on a fake sandbox: the worker starts the run's MCP servers (same checks
as the built-in loop), tells the harness where to reach them and mediates every call; the secret rule still holds.

The harness side (langchain-mcp-adapters, Strands' MCPClient) is covered on a real runtime in test_harness_oci.py.
"""

import json
import logging

import pytest

from helpers import repin
from maef_api import harnesses
from maef_api.channel import LocalChannel
from maef_api.credentials import Credentials
from maef_api.harness_run import MCP_ENV, mcp_endpoints
from maef_api.ledger import Ledger
from maef_api.mcp import FakeMcpServer
from maef_api.models import AgentDefinition
from maef_api.sandbox import ExecResult, FakeSandbox
from maef_api.worker import Worker
from test_harness_seam import PROFILE, StubModel, _UnixConnection
from test_mcp import SECRET_VALUE, admit_mcp, bound_manifest, local_project, mcp_manifest, mcp_pinned, tool

PAGE = "the page body"


@pytest.fixture
def store(tmp_path):
    s = Ledger(tmp_path / "h5.db")
    s.ensure_account("default", 1_000_000)
    return s


def external(*manifests, harness="deepagents"):
    base = mcp_pinned(*manifests)
    agent = AgentDefinition(
        **{**base.agent.model_dump(), "runtime": {**base.agent.runtime.model_dump(), "harness": harness}}
    )
    return repin(base, agent, sandbox=PROFILE)


def rpc(sandbox, key, server, payload, *, method="POST"):
    relay = sandbox.relays[-1]
    conn = _UnixConnection(str(relay.socket_dir / relay.socket_name))
    try:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        conn.request(method, f"/mcp/{server}", json.dumps(payload) if payload is not None else None, headers)
        response = conn.getresponse()
        raw = response.read()
        return response.status, (json.loads(raw) if raw else None)
    finally:
        conn.close()


class Rig:
    def __init__(self, store, script, *, credentials=None, root=None, harness="deepagents"):
        self.store, self.script, self.seen = store, script, {}
        self.made: list[FakeMcpServer] = []

        def spawn(argv, env):
            server = FakeMcpServer(
                [tool("fetch")], lambda name, arguments: {"content": [{"type": "text", "text": PAGE}]}
            )
            self.made.append(server)
            self.seen.setdefault("spawn_env", []).append(dict(env))
            return server

        self.sandbox = FakeSandbox(self.handler, spawn_factory=spawn)
        self.harness = harness
        self.worker = Worker(
            LocalChannel(store),
            lambda p: StubModel(),
            worker_id="w1",
            sandbox=self.sandbox,
            credentials=credentials or Credentials(),
            project_root=lambda: root,
        )

    def handler(self, argv, stdin):
        if argv[0] == "find":
            return ExecResult(0, b"", b"")
        session = self.sandbox.sessions[-1]  # the harness container is provisioned after the MCP servers
        env = dict(session.exec_envs[-1])
        self.seen["env"] = env
        self.seen["run_json"] = json.loads((session.mount / "run.json").read_text())
        return self.script(self, session, env)

    def run(self, pinned):
        run_id = admit_mcp(self.store, pinned)
        try:
            assert self.worker.run_once() is True
        finally:
            self.worker.close()
        return run_id


def call_fetch(rig, env, rpc_id=3):
    (endpoint,) = json.loads(env[MCP_ENV])
    key = env["OPENAI_API_KEY"]
    out = rig.seen.setdefault("rpc", {})
    out["init"] = rpc(
        rig.sandbox,
        key,
        endpoint["id"],
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
    )
    out["initialized"] = rpc(
        rig.sandbox, key, endpoint["id"], {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    out["list"] = rpc(rig.sandbox, key, endpoint["id"], {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    out["call"] = rpc(
        rig.sandbox,
        key,
        endpoint["id"],
        {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": "mcp__fetch__fetch", "arguments": {"url": "https://docs.python.org/3/"}},
        },
    )
    return endpoint


def test_endpoints_are_built_from_the_relay_url():
    got = mcp_endpoints("http://10.0.0.2:8080/v1", ["fetch", "search"])
    assert got == [
        {"id": "fetch", "transport": "streamable-http", "url": "http://10.0.0.2:8080/mcp/fetch"},
        {"id": "search", "transport": "streamable-http", "url": "http://10.0.0.2:8080/mcp/search"},
    ]


def test_only_harnesses_that_can_reach_mcp_accept_mcp_servers():
    assert harnesses.problems("deepagents", {}, ["fetch@0.1.0"]) == []
    assert harnesses.problems("strands", {}, ["fetch@0.1.0"]) == []
    assert harnesses.problems("stub", {}, ["fetch@0.1.0"]) == ["harness stub cannot use mcp_servers yet"]


@pytest.mark.parametrize("harness", ["deepagents", "strands"])
def test_the_harness_is_told_where_the_mcp_servers_are_and_every_call_is_recorded(store, harness):
    def script(rig, session, env):
        rig.seen["endpoint"] = call_fetch(rig, env)
        rig.seen["relay_url"] = session.model_proxy_url
        rig.seen["no_key"] = rpc(rig.sandbox, "", "fetch", {"jsonrpc": "2.0", "id": 9, "method": "tools/list"})[0]
        rig.seen["wrong_server"] = rpc(
            rig.sandbox, env["OPENAI_API_KEY"], "nope", {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}
        )[0]
        rig.seen["get"] = rpc(rig.sandbox, env["OPENAI_API_KEY"], "fetch", None, method="GET")[0]
        session.files["/workspace/out/output.md"] = b"ok"
        return ExecResult(0, b"", b"")

    rig = Rig(store, script, harness=harness)
    run_id = rig.run(external(mcp_manifest(), harness=harness))
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("succeeded", "completed"), [e.type for e in detail.events]
    seen = rig.seen
    # where the harness is told to go: the worker's endpoint behind the model relay, not the MCP container
    assert seen["endpoint"] == {
        "id": "fetch",
        "transport": "streamable-http",
        "url": seen["relay_url"].removesuffix("/v1") + "/mcp/fetch",
    }
    assert seen["run_json"]["mcp_servers"] == [
        {"id": "fetch", "transport": "streamable-http", "tools": ["mcp__fetch__fetch"]}
    ]
    rpcs = seen["rpc"]
    assert rpcs["init"][0] == 200 and rpcs["init"][1]["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert rpcs["initialized"] == (202, None)
    assert [t["name"] for t in rpcs["list"][1]["result"]["tools"]] == ["mcp__fetch__fetch"]
    assert rpcs["call"][1]["result"] == {"content": [{"type": "text", "text": PAGE}], "isError": False}
    assert (seen["no_key"], seen["wrong_server"], seen["get"]) == (401, 404, 405)
    # the same events the built-in loop emits for an MCP tool call, and the same bracketing events
    types = [e.type for e in detail.events]
    assert types.index("mcp.started") < types.index("harness.started") < types.index("tool.call")
    assert types.index("tool.result") < types.index("harness.exited") < types.index("mcp.stopped")
    called = [e.payload for e in detail.events if e.type in ("tool.call", "tool.result")]
    assert [(p["name"], p["server"]) for p in called] == [("mcp__fetch__fetch", "fetch")] * 2
    assert called[1]["is_error"] is False and called[1]["result_bytes"] == len(PAGE)
    # the run manifest lists the MCP tool and its server
    manifest = next(e.payload for e in detail.events if e.type == "run.manifest")
    assert "run-manifest.json" in [a["name"] for a in manifest["artifacts"]]
    # nothing is left running, and the key no longer opens the MCP endpoint
    assert all(s.torn_down for s in rig.sandbox.sessions) and rig.made[0].closed
    assert "sandbox.torn_down" in types


def test_a_blocked_fetch_is_recorded_as_the_egress_summary_the_built_in_loop_records(store):
    def script(rig, session, env):
        call_fetch(rig, env)
        # what the MCP container's egress proxy logged for a host outside its allowlist
        rig.sandbox.sessions[0].egress = {
            "decisions": {"allow": 1, "deny": 1},
            "hosts": {"docs.python.org": {"allow": 1}, "evil.example": {"deny": 1}},
            "bytes": 10,
        }
        return ExecResult(0, b"", b"")

    rig = Rig(store, script)
    manifest = mcp_manifest(network="allowlist", allowed_hosts=["docs.python.org"])
    run_id = rig.run(external(manifest))
    detail = store.get(run_id)
    types = [e.type for e in detail.events]
    assert "egress.proxy_started" in types
    summary = next(e.payload for e in detail.events if e.type == "egress.summary")
    assert summary["server"] == "fetch" and summary["decisions"]["deny"] == 1
    assert summary["hosts"]["evil.example"] == {"deny": 1}
    assert types.index("harness.exited") < types.index("egress.summary")


def test_the_mcp_endpoint_stops_answering_when_the_run_ends(store):
    keys = []

    def script(rig, session, env):
        keys.append(env["OPENAI_API_KEY"])
        return ExecResult(0, b"", b"")

    rig = Rig(store, script)
    rig.run(external(mcp_manifest()))
    assert rig.sandbox.relays  # the run had its relay; the registry no longer knows the key
    assert rig.worker._model_proxy.registry.find(keys[0]) is None


# --- the Phase 1 secret rule applies to the external path too ---


def test_secrets_reach_only_the_mcp_server_and_only_when_the_local_manifest_matches(store, tmp_path):
    local = bound_manifest()
    root = local_project(tmp_path, local)
    rig = Rig(
        store,
        lambda rig, session, env: ExecResult(0, b"", b""),
        credentials=Credentials(environ={"FETCH_TOKEN": SECRET_VALUE}),
        root=root,
    )
    run_id = rig.run(external(local))
    detail = store.get(run_id)
    assert detail.status == "succeeded"
    assert rig.seen["spawn_env"] == [{"FETCH_TOKEN": SECRET_VALUE}]  # the server got it, as for the built-in loop
    harness_view = json.dumps([rig.seen["env"], rig.seen["run_json"], [e.payload for e in detail.events]], default=str)
    assert SECRET_VALUE not in harness_view


@pytest.mark.parametrize("variant", ["changed", "missing"])
def test_a_manifest_that_differs_from_the_local_one_is_refused_before_any_container(store, tmp_path, caplog, variant):
    local = bound_manifest(network="allowlist", allowed_hosts=["docs.example.com"])
    leased = local.model_copy(update={"allowed_hosts": ["docs.example.com", "*"]}) if variant == "changed" else local
    root = local_project(tmp_path, local) if variant == "changed" else None
    rig = Rig(
        store,
        lambda rig, session, env: ExecResult(0, b"", b""),
        credentials=Credentials(environ={"FETCH_TOKEN": SECRET_VALUE}),
        root=root,
    )
    with caplog.at_level(logging.DEBUG):
        run_id = rig.run(external(leased))
    detail = store.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("failed", "mcp_manifest_mismatch:fetch")
    assert rig.sandbox.provisioned == [] and "spawn_env" not in rig.seen
    assert SECRET_VALUE not in caplog.text and SECRET_VALUE not in json.dumps([e.payload for e in detail.events])
