"""Strands harness (H.4): build a Strands agent from /maef/run.json and run it once through the MAEF model proxy.

Reads the run document the worker mounts at /maef/run.json, builds an agent with OpenAIModel pointed at the
proxy, the system prompt, a shell tool rooted at /workspace and a read-only file tool over /maef (or the skills
inlined into the prompt with `skills_mode: inline`), runs it once and writes /workspace/out/output.md.

MCP servers (H.5): `MAEF_MCP_SERVERS` lists the run's MCP endpoints (id, URL). They are the worker's endpoints
behind the same relay as the model, authenticated with the run key; Strands' MCPClient connects over streamable
HTTP and the agent gets their tools, so every call is recorded by the worker.

Exit codes: 0 done, 1 the agent ran but did not finish, 2 unusable input (no run.json or environment), 3 an MCP
server could not be reached (the harness, not the agent, failed).
"""

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

WORKSPACE = Path("/workspace")
AGENT_ROOT = Path("/maef")
TOOL_OUTPUT_LIMIT = 20_000  # characters of one tool result kept for the model


def _message_text(message) -> str:
    parts = []
    for block in (message or {}).get("content") or []:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "".join(parts)


def main() -> int:
    try:
        with open(os.environ.get("MAEF_RUN_JSON", "/maef/run.json"), encoding="utf-8") as f:
            run = json.load(f)
        base_url, key = os.environ["OPENAI_BASE_URL"], os.environ["OPENAI_API_KEY"]
        out_dir = Path(run["output_dir"])
        options = run.get("harness_options") or {}
        skills = run.get("skills") or []
        exec_timeout = float((run.get("limits") or {}).get("exec_timeout_seconds") or 60)
        mcp_servers = json.loads(os.environ.get("MAEF_MCP_SERVERS") or "[]")
        mcp_urls = [(m["id"], m["url"]) for m in mcp_servers]
    except (OSError, KeyError, TypeError, ValueError):
        return 2

    from strands import Agent
    from strands.models.openai import OpenAIModel
    from strands.tools.mcp import MCPClient

    def run_command(argv: list[str], stdin: str | None = None) -> dict:
        """Run a command in the workspace and return its exit code, stdout and stderr."""
        try:
            done = subprocess.run(  # noqa: S603  argv list, no shell; the container is the sandbox
                argv, cwd=WORKSPACE, input=stdin, capture_output=True, text=True, timeout=exec_timeout, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"exit_code": -1, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"}
        return {
            "exit_code": done.returncode,
            "stdout": done.stdout[:TOOL_OUTPUT_LIMIT],
            "stderr": done.stderr[:TOOL_OUTPUT_LIMIT],
        }

    def read_agent_file(path: str) -> str:
        """Read a file of this agent's definition (its skills). Only files under /maef can be read."""
        target = Path(path)
        target = (target if target.is_absolute() else AGENT_ROOT / target).resolve()
        if not target.is_relative_to(AGENT_ROOT.resolve()) or not target.is_file():
            raise ValueError(f"not a readable agent file: {path}")
        return target.read_text(encoding="utf-8", errors="replace")[:TOOL_OUTPUT_LIMIT]

    system, tools = run["system_prompt"], [run_command]
    if options.get("skills_mode") == "inline":
        for path in skills:
            try:
                system += "\n\n" + read_agent_file(path)
            except ValueError:
                continue
    else:
        tools.append(read_agent_file)
    clients = [MCPClient(url=url, headers={"Authorization": f"Bearer {key}"}) for _, url in mcp_urls]
    try:
        with contextlib.ExitStack() as stack:
            try:
                for client in clients:
                    stack.enter_context(client)
                    tools.extend(client.list_tools_sync())
            except Exception as exc:  # noqa: BLE001  # a server that cannot be reached is the harness failing
                print(f"strands harness: MCP servers unreachable: {type(exc).__name__}", file=sys.stderr)
                return 3
            agent = Agent(
                model=OpenAIModel(client_args={"base_url": base_url, "api_key": key}, model_id="maef", params={}),
                system_prompt=system,
                tools=tools,
            )
            result = agent(run["instruction"])
    except Exception as exc:  # noqa: BLE001  # any framework failure means the task did not finish
        print(f"strands harness: the run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "output.md").write_text(_message_text(result.message), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
