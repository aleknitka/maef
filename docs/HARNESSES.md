# Harnesses: other agent frameworks

How MAEF runs agents built with other frameworks - [LangChain Deep Agents](https://docs.langchain.com/oss/python/deepagents/overview) (`deepagents`, MIT),
[AWS Strands Agents](https://strandsagents.com/) (`strands-agents`, Apache-2.0), Claude Code and the Codex CLI -
inside its own sandbox, budget and ledger. A *harness* is the loop that talks to the model; MAEF's own loop is the default (`maef`), and an
external harness runs the same agent in a container instead. This page covers what each harness is, when to use
one, and how they are configured.

## Status

- **H.1, the model proxy: implemented** (`apps/api/maef_api/proxy.py`, with the accounting in `model_call.py`).
  An OpenAI-compatible `/v1/chat/completions` and `/v1/responses` over the run's `ModelAdapter`.
  The harness holds a run-scoped bearer key that works only while the run is attached and is revoked at run end.
  Every call goes through `ModelAccountant.call`, the same code as the built-in loop, so events, usage, transcript
  and budget match a direct run. A golden test shows a proxied run gives the same events, tokens, transcript and
  upstream request bodies as a direct run. Details are in `packages/contracts/CONTRACTS.md`, "Model proxy".
- **H.2, the harness seam: implemented.** `runtime.harness` and `runtime.harness_options`
  (`apps/api/maef_api/harnesses.py`), the external launcher in `worker.py` and `harness_run.py`, the relay in
  `model_relay.py`, and the stub harness in
  `harnesses/stub/`. A harness container gets only the run's internal network and a read-only `/maef`. It reaches the
  proxy through a relay container, over a Unix socket. Details are in "run.json and exit codes" below and in
  `packages/contracts/CONTRACTS.md`, "Harness seam". Verified end to end on rootful docker. The rootless podman and
  rootless docker user paths are implemented but not yet run.
- **H.3, the Deep Agents adapter: implemented** (`harnesses/deepagents/`: the locked `requirements.txt`, the
  `Containerfile` on the pinned python base, and `entry.py` behind `maef-harness-run`). It builds a deep agent with
  `ChatOpenAI` pointed at the proxy, the system prompt, skills from the read-only `/maef` mount (a composite
  backend: shell on `/workspace`, filesystem on `/maef`), `LocalShellBackend(root_dir="/workspace")` for
  `execute`, and `harness_options` (`subagents`, default true; `planning`, default false, adds `write_todos`).
  Writes `/workspace/out/output.md`. The OCI test runs it end to end on the fake model, checks that every call is
  counted, that the TDD trace reads its transcript, and that the manifest records the framework and version.
  - The image is built locally for the test (`localhost/maef-harness-deepagents:local`), so a worker needs
    `MAEF_ALLOW_UNPINNED_IMAGES=1`; a shipped image is pinned by digest.
- **H.4, the Strands adapter: implemented** (`harnesses/strands/`: the locked `requirements.txt` for
  `strands-agents[openai]` 1.69.0, the `Containerfile` and `entry.py` behind `maef-harness-run`). It builds an
  `Agent` with `OpenAIModel(client_args={"base_url": proxy}, model_id="maef")`, the system prompt, a `run_command`
  shell tool rooted at `/workspace` and, unless `harness_options.skills_mode` is `inline` (which appends the skill
  files to the prompt), a read-only `read_agent_file` tool over `/maef`. It writes `/workspace/out/output.md`.
  The same OCI test covers it: run succeeds, every call counted, TDD trace reads the transcript, manifest records
  the framework and version. Its image is built locally too (`MAEF_ALLOW_UNPINNED_IMAGES=1`).
- **H.5, MCP for external harnesses: implemented**. `deepagents` and `strands` use the run's MCP servers
  through the worker's `/mcp/<id>` endpoint on the model proxy; see "MCP servers" below. An OCI test covers both
  harnesses with a stdlib test MCP server. The live `research-analyst` fetch run is not done (it needs internet and a
  model).
- **H.7, the Claude Code arm: implemented** (`harnesses/claude-code/`: the `Containerfile` installing
  `@anthropic-ai/claude-code` 2.1.346 at build time - proprietary, never redistributed - and `entry.js` behind
  `maef-harness-run`). It maps the run's proxy URL and key to `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN`
  (stripping the OpenAI-style `/v1`), installs the skills under `~/.claude/skills`, writes the system prompt to
  `~/.claude/CLAUDE.md` and runs `claude -p <instruction> --dangerously-skip-permissions` (the container is the
  sandbox). The OCI test runs it on the fake model through the proxy. The terms question is still the owner's call before this ships.
- **H.7, the Codex CLI arm: implemented** (`harnesses/codex/`: the `Containerfile` installing
  `@openai/codex` 0.177.4 on the pinned Debian node image, since the npm package ships glibc binaries, and `entry.js`
  behind `maef-harness-run`). It writes `$CODEX_HOME/config.toml` with `model_provider = "maef"` and a
  `[model_providers.maef]` block (`base_url` = the run's proxy URL, `env_key = "OPENAI_API_KEY"`, `wire_api =
  "responses"`), `approval_policy = "never"`, analytics, feedback, history and update checks off (all validated with
  `codex exec --strict-config`, which rejects unknown keys), writes the system prompt to `$CODEX_HOME/AGENTS.md` and the
  skills under `$CODEX_HOME/skills`, and runs `codex exec --dangerously-bypass-approvals-and-sandbox -o
  /workspace/out/output.md` (the container is the sandbox). The config (no key in it) is kept as the
  `codex-config.toml` artifact. Codex sends `namespace` and `web_search` tools on every call; the proxy drops them and
  names them in the ignored parameters. MCP servers are refused. The OCI test runs it on the fake model through the
  proxy.
- **H.6 (fair comparison): spec and fake-model run done; the paid run is pending the owner's approval.**
  The spec is `experiments/examples/harness-comparison.yaml` (135 runs), with a 9-run pilot in
  `harness-comparison-pilot.yaml`. The arms differ only in `runtime.harness`. The fake-model OCI test runs all three
  harnesses, and their manifests are equal apart from `harness` and the agent digest, which covers the overlay. The
  metric sets are identical. See "Running the comparison" below.

## Why

The harness, meaning the loop that calls the model and runs tools, is a factor in an agent's results, just like the
model or the prompt. Deep Agents adds planning (`write_todos`), a virtual filesystem, subagents (`task`) and skills on
top of LangGraph. Strands is a model-driven loop with native Bedrock support, MCP tools and multi-agent patterns
(swarm, graph). MAEF should be able to:

1. **compare them fairly** with MAEF's own loop: same model, tasks, sandbox, budget and hidden grading
   ([use case 11](USE_CASES.md#11-comparing-agent-frameworks));
2. **run agents already written** in either framework, contained and budgeted, as off-the-shelf specialists
   ([use case 2](USE_CASES.md#2-off-the-shelf-specialist-agents)).

## Design: the harness runs inside the sandbox; the model is reached only through MAEF

```
worker ── provision ──► podman or docker, per run
   │                      ├─ run network (internal: no route out, no default network)
   │                      │    harness container  (pinned image: deepagents or strands + MAEF entry point)
   │                      │      reads /maef/run.json (read-only mount), works in /workspace, writes /workspace/out/
   │                      │      no socket mount
   │                      │      OPENAI_BASE_URL=http://<relay-ip>:8080/v1   (no other route out)
   │                      │    relay container  (TCP :8080 ──► one Unix socket; the only way out)
   │                      │      mounts the worker's socket directory read-only; accepts the run network's subnet only
   │                      └─ MCP server containers (as today, behind the egress allowlist)
   │
   └── model proxy (in the worker, Unix socket in a 0700 directory, socket 0600) ── MAEF ModelAdapter ──► OpenRouter ...
         OpenAI-compatible endpoint; run-scoped key; counts tokens and cost; enforces the budget;
         records every request and response as the transcript; refuses calls once the budget is spent
```

Why this shape:

- **Equal footing.** Every harness reaches the model through the same proxy, so tokens, cost, latency, budget limits
  and transcripts are measured the same way for all of them. Subagent calls (Deep Agents `task`, Strands swarm) go
  through the proxy too, so they are counted and can't escape the budget.
- **Real containment.** The framework's own code and tools run in the sandbox. Deep Agents' `LocalShellBackend` and
  Strands' shell and file tools have no isolation of their own, and here they don't need it: the container provides
  it (no network, read-only root, capped memory and processes, user nobody).
- **Any model profile.** The proxy is a thin OpenAI-compatible front over MAEF's existing adapters, so a Bedrock,
  Anthropic or Ollama profile works for every harness, not only what each framework supports.
- **Dependency isolation.** LangChain/LangGraph and Strands dependencies live in their images, locked and pinned by
  digest, not in MAEF's own environment.
- **The same process metrics.** Tool calls appear in model responses and tool results in the next request, so the
  transcript from the proxy feeds the TDD trace and the other metrics for any harness.

The alternative, importing the frameworks into the worker and routing their tools to MAEF's sandbox, needs less code
at first. But the framework then runs on the host, its dependencies collide with MAEF's, and its measurements depend
on hooks each framework exposes differently. Not recommended.

### run.json and exit codes

The worker builds `/maef/run.json` with `build_run_json` (`harness_run.py`), writes it with the skill files into a
temporary directory (keys sorted), and mounts that directory read-only at `/maef`. The document holds no run key and
no provider credential. The keys are:

- `schema_version` (`"1"`), `run_id`, `instruction`, `system_prompt`;
- `skills`: paths under `/maef/skills/`;
- `tools`: name, description and input schema of each built-in tool granted, as the built-in loop would offer them;
- `model_settings`: for information only. The proxy applies the agent's settings whatever the harness sends;
- `harness_options`: the agent's `runtime.harness_options`;
- `limits`: `max_tokens`, `max_duration_seconds`, `max_turns`, `max_output_tokens`, `exec_timeout_seconds`,
  `max_tool_result_bytes`;
- `mcp_servers`: the run's MCP servers, each `{id, transport, tools}` with the tool names as the built-in loop shows
  them (H.5, see "MCP servers"). Always present, empty when the run has none;
- `output_dir`: `/workspace/out`.

Example (the values are illustrative; the keys are in the order the file has them):

```json
{
  "harness_options": {"max_chars": 2000},
  "instruction": "Summarise docs/notes.md in three bullets.",
  "limits": {
    "exec_timeout_seconds": 60.0,
    "max_duration_seconds": 600,
    "max_output_tokens": 4096,
    "max_tokens": 200000,
    "max_tool_result_bytes": 65536,
    "max_turns": 20
  },
  "mcp_servers": [],
  "model_settings": {
    "temperature": {"status": "sent", "value": 0.2, "wire_name": "temperature"}
  },
  "output_dir": "/workspace/out",
  "run_id": "2c1f0d4e5a6b4c7d8e9f0a1b2c3d4e5f",
  "schema_version": "1",
  "skills": ["/maef/skills/research/SKILL.md"],
  "system_prompt": "You are a careful analyst.",
  "tools": [
    {"description": "Read a file of the agent's skills folder.", "input_schema": {"type": "object"}, "name": "read_agent_file"}
  ]
}
```

The entry point gets its environment from the worker, not from the file: `OPENAI_BASE_URL` (the relay URL),
`OPENAI_API_KEY` (the run key) and `MAEF_RUN_JSON` (`/maef/run.json`). A run with MCP servers also gets `MAEF_MCP_SERVERS` (see "MCP servers"). The stub's entry point is
`python /opt/maef-harness/entry.py`. The `maef-harness-run` name above is the planned entry point for the shipped
images (H.3, H.4).

An entry point reports its result through its exit code (`harness_ending` in `harness_run.py`):

| Exit code | Meaning | Run ends as | Class |
|---|---|---|---|
| 0 | finished and wrote `/workspace/out/` | `succeeded`, `completed` | agent |
| 1 | ran, but could not complete the task | `failed`, `harness_failed` | agent |
| anything else (2 for bad input, 128+n for a signal, 137 for an out-of-memory kill, negative when killed by the worker) | the harness broke | `failed`, `harness_error:<code>` | infrastructure |

The proxy and the platform decide first. The rules are checked in this order, and the first that applies decides:

1. the user cancelled: `cancelled`, `cancelled_by_user`;
2. the proxy refused or failed a call (budget spent, provider error, provider mismatch, setting rejected): the reason
   the built-in loop would end with. The container is stopped at once, so the exit code is not used;
3. the run's duration ran out: `failed`, `duration_exhausted`;
4. stdout or stderr passed the 8 MiB cap: `harness_error:output_limit`; killed by the worker: `harness_error:killed`;
5. the exit code, as in the table.

The stub exits 1 when its model call fails and 2 when `run.json` or its environment is unusable.

## How an agent definition maps

`agent.yaml` gets `runtime.harness`:

```yaml
runtime:
  harness: deepagents        # maef (default) | deepagents | strands
  harness_options:           # passed to the adapter, recorded in the manifest
    subagents: true          # deepagents: keep the general-purpose subagent
    planning: true           # deepagents: write_todos
```

| MAEF definition | MAEF loop | Deep Agents | Strands |
|---|---|---|---|
| `instructions` (SYSTEM.md) | system prompt | `system_prompt` | `system_prompt` |
| skills | `read_agent_file` | native `skills` (SKILL.md folders, read through its filesystem) | a read-only file tool over the skills folder (or inline, with `skills_mode`) |
| `run_command` | sandbox exec | `execute` via a shell backend rooted at `/workspace` | a `shell` tool restricted to `/workspace` |
| `read_agent_file` | built-in | filesystem tools with read-only permissions on `/maef/agent` | file-read tool on `/maef/agent` |
| MCP servers | MAEF MCP containers | `langchain-mcp-adapters` to the worker's endpoint for each server | `MCPClient` to the worker's endpoint for each server |
| model settings | adapter | `ChatOpenAI(base_url=proxy, ...)` | `OpenAIModel(client_args={"base_url": proxy}, params=...)` |
| budget | budget guard | proxy (tokens, turns as model calls, time) | proxy |
| outputs | `/workspace/out/*` | same | same |

Each image has one entry point, `maef-harness-run`, that reads `/maef/run.json` (instruction, rendered system prompt,
skill paths, tool grants, model settings, harness options), builds the framework's agent, runs it once, writes
`/workspace/out/output.md`, and exits with a status the worker maps to a run ending. The worker records the harness
name, image digest and framework version in the run manifest.

## MCP servers

MCP servers in MAEF are stdio-only, and the harness container has no network, so an external harness cannot reach a
server directly. The worker mediates instead. It starts each server as it does for the built-in loop, then offers the
server's tool set at `POST /mcp/<server id>` on the model proxy. That is the one route the harness already reaches,
through the same relay and run key. The harness reads its endpoints from `MAEF_MCP_SERVERS` and loads the tools with
its framework's MCP client: `langchain-mcp-adapters` in Deep Agents, `MCPClient` in Strands.

Why mediation:

- **Containment is unchanged.** The MCP containers are the ones the built-in loop uses, with the same manifest and
  secret checks and the same egress allowlist. The harness container gets no route to them and no secret. A denied
  fetch is blocked by the egress proxy and counted in the server's `egress.summary`.
- **Events are identical.** Every call goes through the worker's tool set, so the budget, the output cap and the
  refusal of unknown tools apply, and the worker writes the native `tool.call` and `tool.result` events (with
  `server`). An external run and a built-in run therefore record the same events for the same tool calls.
- **No new route out.** The endpoints sit behind the relay and the run key that already carry the model calls.

The wire contract (endpoints, status codes, `MAEF_MCP_SERVERS`, `run.json` `mcp_servers`, exit code 3) is in
`packages/contracts/CONTRACTS.md`, "MCP servers for external harnesses". A harness that cannot reach a server exits 3,
which is an infrastructure ending (`harness_error:3`).

## Packages

| # | Package | Work | Size | Closed when |
|---|---|---|---|---|
| H.1 | Model proxy | OpenAI-compatible `/v1/chat/completions` and `/v1/responses`, and Anthropic `/v1/messages` (streaming and not), over `ModelAdapter`, run-scoped key, budget enforcement, transcript and token events like the MAEF loop; reachable only on the run's internal network | M | MAEF's own loop can run through the proxy with identical events and token counts (tested with the fake model) |
| H.2 | Harness seam | `runtime.harness` and `harness_options` in the schema and lint; the worker provisions a harness container, writes `/maef/run.json`, mounts skills read-only, collects outputs, maps exit status; manifest fields | M | a stub harness image (a 20-line script calling the proxy) completes a run end to end |
| H.3 | Deep Agents adapter | `harnesses/deepagents/`: locked dependencies, image pinned by digest, `maef-harness-run` mapping the table above | M | `tdd-engineer` with `harness: deepagents` runs on the fake model; the TDD trace reads its transcript |
| H.4 | Strands adapter | `harnesses/strands/`: same for `strands-agents[openai]` | M | same check with `harness: strands` |
| H.5 | MCP for external harnesses (done) | connect both adapters to MAEF's MCP containers, through the worker's endpoint for each server (see "MCP servers") | S | `research-analyst` runs under each harness with the fetch MCP behind the allowlist. The OCI test covers both harnesses on a stdlib test server; the live run is not done |
| H.6 | Fair comparison (spec and fake run done) | an experiment spec with three arms (maef, deepagents, strands), same model and seeds; report per harness | S | the spec lints and runs on the fake model: done. The paid run is pending the owner's approval of the model (worst case $0.25 for the pilot and $3.78 for the full run; expected about $0.03 and $0.45) |

Order: H.1 → H.2 → H.3 and H.4 in parallel → H.5 → H.6. H.1–H.4 need the run manifest (2.1) and are safest after
the budget fixes (1.1, 1.2), because the proxy becomes the budget's enforcement point for external harnesses.
H.6 needs experiments (phase 3).

## Running the comparison

The comparison is `experiments/examples/harness-comparison.yaml`: the `tdd-engineer` agent on bowling, validation
seeds, with three arms (`maef`, `deepagents`, `strands`) that differ only in `runtime.harness`. All three use the
`openrouter-harness` model profile (`openai/gpt-oss-20b`, pinned to one provider). The `fixed` list names every other
factor, so the spec is refused if an arm changes a model setting, a skill, a tool, the budget or the sandbox.

- The pilot runs 9 runs (seed 1, three noise levels, one repeat) under a $0.30 ceiling. Use it to check that pass
  rates are neither stuck at 0 nor at 1 before the full run.
- The full run is 135 runs (seeds 1 to 5, three noise levels, three repeats) under a $1.50 ceiling.
- Each arm's budget is 200,000 tokens and 30 turns.

`scripts/run-harness-comparison.sh [--pilot]` runs either spec end to end. It makes real, paid model calls, so run it
only after the owner has approved the model. It checks the key file, builds the two framework images locally, runs
`maef experiment plan` (which must print `factors under test: harness`) and `estimate`, runs the experiment, and writes
the report to `docs/experiments/`. The commands and the cost are in [RUNNING.md](RUNNING.md#the-harness-comparison).

## Spike: Claude Code and Codex CLI as harness arms (H.7)

Checked 2026-12-13 against the vendors' docs. Both CLIs can be driven headless and pointed at a custom endpoint,
but they speak different wire protocols, and MAEF's proxy speaks only one of them today.

### What works per CLI

| | Claude Code | Codex CLI |
|---|---|---|
| Package | `@anthropic-ai/claude-code`, or the `@anthropic-ai/claude-agent-sdk` wrapper | `@openai/codex` (also a Rust binary) |
| Headless mode | `claude -p "<prompt>"` (print mode), `--output-format stream-json`, `--max-turns`, `--model` | `codex exec "<prompt>"`, `--json`, `-C <dir>`, `--model`, `-c key=value` |
| Base URL | `ANTHROPIC_BASE_URL` (+ `ANTHROPIC_AUTH_TOKEN` as a bearer, `ANTHROPIC_API_KEY`, or an `apiKeyHelper`) | `model_providers.<id>.base_url` in `$CODEX_HOME/config.toml`, with `env_key` naming the key's variable |
| Wire protocol | Anthropic Messages: `/v1/messages`, optionally `/v1/messages/count_tokens`, with `anthropic-version`/`anthropic-beta` headers | OpenAI: `wire_api = "chat"` (`/chat/completions`) or `"responses"` |
| Non-interactive permissions | `--dangerously-skip-permissions`, or `--allowedTools`; the container is the real sandbox | `--full-auto`, `--sandbox`, or `--dangerously-bypass-approvals-and-sandbox` |
| Config injection | `~/.claude/settings.json` (an `env` block), project `.claude/settings.json`, `CLAUDE.md`, plugins from marketplaces, skills folders | `$CODEX_HOME/config.toml`, `AGENTS.md`, `-c` overrides |
| Telemetry off | env switches (to confirm against current docs) | check `config.toml` options |

### The proxy gap

MAEF's proxy speaks `/v1/chat/completions`, `/v1/responses` and `/v1/messages`, all over the
same accounting path, so both CLIs can be pointed at it. Codex needs `wire_api = "responses"`, since current Codex
no longer supports `"chat"`. The chat route stays for other clients.

### Licence and terms

- **Codex CLI** is open source (Apache-2.0), so it can be baked into a pinned image and shipped.
- **Claude Code** is proprietary, distributed on npm under Anthropic's terms. Do not redistribute it inside an
  image: install it at build time and have the user supply their own credential. Anthropic documents custom
  gateways (`ANTHROPIC_BASE_URL`), but using the CLI to drive a non-Anthropic model still has to be checked
  against the current Commercial Terms before MAEF ships it as an arm.

### Go / no-go

- **Codex CLI: go, and implemented** (see Status). Apache-2.0, OpenAI-compatible config, a clean headless
  mode. The manifest records the CLI version; the injected config is an artifact. MCP support is not wired.
- **Claude Code: the Messages endpoint landed** and the harness is implemented (see Status).
  What remains is the owner's terms check before it ships as an arm, and MCP support if it should have it.

## Open points

- Strands' native Bedrock path skips the proxy. Supported only through the proxy at first, so measurement stays
  equal; a native mode could come later for "run my existing Strands agent as it is" (use case 2), clearly marked as
  measured differently.
- Deep Agents can stream LangGraph events with more detail (planning state, subagent tree). Worth recording as extra
  artifacts in H.3, not needed for the comparison.
- Framework versions move fast (Strands releases about weekly). Images are rebuilt by explicit pull requests, and the
  framework version is part of every run's manifest.
