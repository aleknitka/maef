"""Deep Agents harness (H.3): build a deep agent from /maef/run.json and run it once through the MAEF model proxy.

Reads the run document the worker mounts at /maef/run.json, builds a deep agent with ChatOpenAI pointed at the
proxy, skills read from the read-only /maef mount, a shell backend rooted at /workspace, and the agent's
harness_options (subagents, planning). Writes /workspace/out/output.md.

MCP servers (H.5): `MAEF_MCP_SERVERS` lists the run's MCP endpoints (id, URL). They are the worker's endpoints
behind the same relay as the model, authenticated with the run key; their tools are loaded with
langchain-mcp-adapters and handed to the agent, so every call is recorded by the worker.

Exit codes: 0 done, 1 the agent ran but did not finish, 2 unusable input (no run.json or environment), 3 an MCP
server could not be reached (the harness, not the agent, failed).
"""

import asyncio
import json
import os
import sys
from pathlib import Path


def _reply_text(result: dict) -> str:
    """The last AI message's text, or '' - the agent may end on a tool message."""
    for message in reversed(result.get("messages") or []):
        if getattr(message, "type", "") != "ai":
            continue
        content = message.content
        if isinstance(content, str):
            return content
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def main() -> int:
    try:
        with open(os.environ.get("MAEF_RUN_JSON", "/maef/run.json"), encoding="utf-8") as f:
            run = json.load(f)
        base_url, key = os.environ["OPENAI_BASE_URL"], os.environ["OPENAI_API_KEY"]
        out_dir = Path(run["output_dir"])
        options = run.get("harness_options") or {}
        # run.json lists skill files; deep agents wants the source folders that hold them.
        skills = sorted({str(Path(p).parent.parent) for p in run.get("skills") or []})
        mcp_servers = json.loads(os.environ.get("MAEF_MCP_SERVERS") or "[]")
        connections = {
            m["id"]: {"transport": "streamable_http", "url": m["url"], "headers": {"Authorization": f"Bearer {key}"}}
            for m in mcp_servers
        }
    except (OSError, KeyError, TypeError, ValueError):
        return 2

    from deepagents import HarnessProfile, create_deep_agent, register_harness_profile
    from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
    from deepagents.middleware.filesystem import FilesystemPermission
    from deepagents.profiles.harness.harness_profiles import GeneralPurposeSubagentProfile
    from langchain.agents.middleware import TodoListMiddleware
    from langchain_openai import ChatOpenAI

    if options.get("subagents") is False:
        register_harness_profile(
            "openai", HarnessProfile(general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False))
        )
    mcp_tools = []
    if connections:
        from langchain_mcp_adapters.client import MultiServerMCPClient

        try:
            mcp_tools = asyncio.run(MultiServerMCPClient(connections).get_tools())
        except Exception as exc:  # noqa: BLE001  # a server that cannot be reached is the harness failing
            print(f"deepagents harness: MCP servers unreachable: {type(exc).__name__}", file=sys.stderr)
            return 3
    backend = CompositeBackend(
        default=LocalShellBackend(root_dir="/workspace"),
        routes={"/maef/": FilesystemBackend(root_dir="/maef")},
    )
    agent = create_deep_agent(
        model=ChatOpenAI(model="maef", base_url=base_url, api_key=key),
        system_prompt=run["system_prompt"],
        tools=mcp_tools,
        skills=skills or None,
        backend=backend,
        middleware=[TodoListMiddleware()] if options.get("planning") else [],
        permissions=[FilesystemPermission(operations=["write"], paths=["/maef/**"], mode="deny")],
    )
    turns = int((run.get("limits") or {}).get("max_turns") or 10)
    task = {"messages": [{"role": "user", "content": run["instruction"]}]}
    config = {"recursion_limit": max(2 * turns + 1, 12)}
    try:
        # MCP tools are async-only, so a run with MCP servers runs on the async interface.
        result = asyncio.run(agent.ainvoke(task, config=config)) if mcp_tools else agent.invoke(task, config=config)
    except Exception as exc:  # noqa: BLE001  # any framework failure means the task did not finish
        print(f"deepagents harness: the run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "output.md").write_text(_reply_text(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
