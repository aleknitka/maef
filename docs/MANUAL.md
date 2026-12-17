# MAEF user manual

MAEF runs specialist AI agents for you, safely and within a budget, on your own machine. You describe an
agent in a few text files, hand it a task, and MAEF checks the request, reserves a token budget, runs the
agent in an isolated worker process, records what happened and stores the result as a file.

This page is the entry point for *using* MAEF. The deep documentation is in the table at the end.

## Try it in one minute

No model, no key, no network, no containers. After `uv sync`, one command runs a real two-arm experiment against a
built-in fake model and prints the report:

```bash
uv sync
uv run maef demo            # about 20 seconds; nothing is installed or left behind
```

It compares an agent with and without one extra skill, over 5 seeds at 3 difficulty levels, each run twice, because
a model can answer the same question differently each time. A trimmed sample of what it prints:

```text
| metric             | plain (baseline)               | careful                        |
| hidden_pass_rate@2 | 0.444 [0.378, 0.511], sd 0.183 | 0.85 [0.806, 0.894], sd 0.158  |
| tokens_total@1     | 290 [282, 297], sd 26          | 259 [254, 264], sd 9.93        |

- careful vs plain on hidden_pass_rate: +0.41 (95% CI +0.32 to +0.49), better (n=15 instances)

How to read this
  Arm: one version of the agent. `plain` is the agent as written; `careful` adds one skill (double-checking).
  Effect: careful minus plain on the share of questions answered right is +0.41 (95% interval +0.32 to +0.49).
  Verdict: `better` means the interval stays above zero and the test agrees: the extra skill really helped, not just luck.
```

Options: `--keep DIR` keeps the demo project to look around, `--seeds N` and `--repeats N` change the sizes (try
`--seeds 1 --repeats 1` to see MAEF refuse to call a winner on too little data), `--json` prints the full report.
The demo never reads your configuration or keys and only listens on 127.0.0.1.

## What you need

- [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 for you)
- [Podman](https://podman.io) (or Docker) for the sandboxes
- a local model server: [Ollama](https://ollama.com) or LM Studio
- from the checkout, `uv sync` installs the `maef` command

Commands below are written as `maef ...`; inside the checkout run them as `uv run maef ...`.

## First run, in five steps

1. **Get a model.**

   ```bash
   ollama pull qwen3:8b          # any model that supports tool calling
   ```

2. **Set up this project.** It writes `model-profiles/local-default.yaml`, `artifacts/` and the
   SQLite database `runs/maef.db`:

   ```bash
   maef init                     # or: maef init --backend lmstudio --model-id <name>
   ```

   There is no local model? `maef init --backend openrouter` uses a free hosted model (export
   `OPENROUTER_API_KEY` first; prompts then leave your machine).

3. **Create the keys** the API and the worker authenticate with:

   ```bash
   export MAEF_API_TOKEN=$(maef admin token create --name me --scopes read,runs:write,experiments:write)
   export MAEF_WORKER_CREDENTIAL=$(maef admin worker create --id worker-1)
   ```

4. **Start the API and the worker**, in two terminals, with the same exports:

   ```bash
   MAEF_EXECUTION_ENABLED=1 MAEF_ALLOW_DIRTY=1 make api    # terminal 1
   make worker                                            # terminal 2
   ```

   `MAEF_EXECUTION_ENABLED=1` is what allows runs to start; without it the API answers 501.
   `MAEF_ALLOW_DIRTY=1` allows a checkout with uncommitted changes. The API listens on port 8765
   (`make api PORT=9000` changes it; set `MAEF_API_URL` to match for the worker and the CLI).

5. **Give the starter agent a task.** `hello` needs only the model: no container, no MCP server.

   ```bash
   maef run hello "What time is it?" --wait
   ```

   Next, try `research-analyst`. It reads web pages through an MCP `fetch` server, so it needs a working container
   runtime (check with `maef doctor --containers`):

   ```bash
   maef run research-analyst "Summarise what HTTP caching headers do" --wait
   ```

That is the whole loop. `maef agents` lists the agents, `maef status <run_id>` shows a run,
`maef result <run_id>` prints its output, `maef events <run_id>` the event log.

Prefer a screen? `make tui` (needs [Bun](https://bun.sh); `cd apps/tui && bun install` once).

## The ideas you need

| Term | Meaning |
|---|---|
| **Agent** | A folder in `agents/` with `agent.yaml` (settings) and instruction files. Kept in Git, so every change is reviewable. |
| **Run** | One task given to one agent: a status, a budget, an event log and result files. |
| **API** | The front desk: checks requests, reserves budgets, keeps the log, hands out work. It never runs agent code. |
| **Worker** | The process that runs agents: asks the API for work, calls the model, runs tools, reports back. |
| **Model profile** | Which model server to call and how (`model-profiles/*.yaml`). Per machine, never committed, no secrets. |
| **Sandbox** | A locked-down container for running commands: read-only, no network, no special permissions. |
| **MCP server** | A packaged tool (for example "fetch a web page") that runs in its own container behind a filtering proxy. |
| **Budget** | Token limits per run, reserved up front; unused tokens are returned. |
| **Artifact** | A result file, stored under its sha256 fingerprint and checked every time it is read. |
| **Harness** | The loop that drives the model. `maef` is built in; `deepagents`, `strands`, `claude-code` and `codex` run as sandboxed containers (see HARNESSES.md). |

For the full list of terms, with plain definitions, see [CONCEPTS.md](CONCEPTS.md).

## Everyday workflows

### Run a task and read the result

```bash
maef preview research-analyst "Extract the action items from notes.md"   # what would be sent
maef run research-analyst "Extract the action items from notes.md" --wait
maef status <run_id>            # status, budget, ending
maef events <run_id>           # the event log, one line per event
maef artifacts <run_id>        # result files with their digests
maef result <run_id>           # the agent's output.md
maef get <digest> -o notes.json # download one artifact
maef cancel <run_id>           # stop it
```

### Write your own agent

An agent is a folder under `agents/` with `agent.yaml` (id, version, model profile, sandbox profile,
budget, outputs, skills, MCP servers) and its instruction files (for example `SYSTEM.md`). Then:

```bash
maef lint                      # validate every definition in the repository
```

To change an agent on a server with authoring enabled (`MAEF_AUTHORING_ENABLED=1`), drafts keep the
change on its own Git branch until a human merges it:

```bash
maef draft new research-analyst
maef draft write <draft_id> SYSTEM.md SYSTEM.md
maef draft review <draft_id>
maef draft publish <draft_id> -m "Say what changed"
```

### Run an experiment

An experiment is one YAML spec: arms, the task, seeds, repeats, metrics. It expands to many runs.

```bash
maef experiment validate experiments/examples/reasoning-effort.yaml
maef experiment plan experiments/examples/reasoning-effort.yaml       # every run it expands to
maef experiment estimate experiments/examples/reasoning-effort.yaml   # what it should cost
maef experiment run experiments/examples/reasoning-effort.yaml --yes
maef experiment status <id>
maef experiment report <id>      # paired comparisons, intervals, losses, cost
maef experiment attribute <id> --metric hidden_pass_rate
maef experiment results <id> > runs.csv   # one row per run, for pandas (see ANALYSIS.md)
maef experiment list
```

Before a paid experiment, `maef experiment power --experiment <pilot> --metric hidden_pass_rate --effect 0.1`
says how many seeds and repeats you need to detect an effect of that size (see STATISTICS.md).

### Watch the budget

Every run reserves its worst case up front against the run budget and the account's cap. A call that
does not fit is refused with 429 `budget_exhausted`; the run ends cleanly and the unused tokens are
returned. See BUDGETS_OBSERVABILITY.md for the details and the Prometheus/OpenTelemetry side.

### Use MAEF from another assistant

Claude Code, Codex or any MCP client can delegate to MAEF without loading the agent's tools or secrets:

```bash
maef mcp                       # the stdio MCP gateway
```

See RUNNING.md for the client configuration.

### Benchmark an agent

```bash
maef bench variant --family bowling --seed 7 --noise 2
maef bench run --family bowling --seed 7 --noise 2 --agent tdd-engineer --out bench-results
maef bench report <run_id> --family bowling --seed 7 --noise 2 --out bench-results
maef bench replay <run_id>     # turn by turn: replies, tool calls, running tokens and cost
```

`maef eval run <suite>` runs golden-task evals. See BENCHMARKS.md.

## The CLI at a glance

| Group | Commands |
|---|---|
| Agents | `agents`, `agent` (`render`, `promote`, `gate`, `tag`, `info`, `bundle`, `install`), `lint`, `draft` |
| Runs | `preview`, `run`, `status`, `events`, `cancel`, `artifacts`, `result`, `get`, `runs` |
| Decisions | `decide` |
| Experiments | `experiment` (`validate`, `plan`, `estimate`, `power`, `run`, `stop`, `status`, `report`, `attribute`, `results`, `list`) |
| Metrics | `metrics` (`list`, `rescore`) |
| Benchmarks and evals | `bench` (`variant`, `run`, `report`, `replay`), `eval run` |
| Tasks | `task` (`new`, `lint`, `preview`, `import`) |
| Components and registry | `component` (`digest`, `lint`), `lock`, `plan`, `apply`, `state`, `push`, `pull`, `alias` (`set`, `show`, `history`), `plugin import` |
| Serving | `api`, `worker`, `mcp` |
| Setup and admin | `init`, `admin` (`token`, `worker`, `account`), `doctor`, `demo`, `schema`, `otel` |

Every command takes `-h`; `maef <group> <command> -h` prints its options.

## Configuration

- **`maef.toml`** marks a folder as a project (written by `maef init`). Run `maef` from it or any
  subfolder, or set `MAEF_HOME`.
- **Model profiles** live in `model-profiles/` (never committed, never hold secrets).
- **Environment variables** you will meet first: `MAEF_API_URL`, `MAEF_API_TOKEN`, `MAEF_DB`,
  `MAEF_HOME`, `MAEF_EXECUTION_ENABLED`, `MAEF_RECORD_TRANSCRIPT` (opt-in transcript artifact),
  `MAEF_AUTHORING_ENABLED`. RUNNING.md has the full list.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `501` when submitting a run | The API was started without `MAEF_EXECUTION_ENABLED=1`. |
| `401` from the API or the CLI | `MAEF_API_TOKEN` is missing or revoked: create one with `maef admin token create`. |
| The worker starts but no run moves | It has no credential (`MAEF_WORKER_CREDENTIAL`) or the API is not reachable. |
| `429 budget_exhausted` | The run or the account is out of tokens: raise the budget or reset the account period. |
| `sandbox_unavailable` | No usable container runtime, or a rootless requirement the runtime does not meet (see SECURITY.md). |
| `Address already in use` from `make api` | Port 8765 belongs to another program. Run `make api PORT=9000` and `export MAEF_API_URL=http://127.0.0.1:9000` in the worker's and CLI's shell. `maef doctor` shows who answers. |
| The worker logs `connection_error`, `HTTP 404` or `HTTP 401` with a URL | It backs off (2 s up to 60 s) and keeps trying. Connection error: the API is not running or `MAEF_API_URL` has the wrong port. 404: another program owns that port. 401: wrong `MAEF_WORKER_CREDENTIAL`. |
| `run failed: mcp_unavailable:fetch` | The agent needs an MCP server in a container and the container runtime failed. Run `maef doctor --containers`, or try the `hello` agent, which needs none. |
| Podman: `netavark` / `nft` error | Podman networking needs nftables. Install it (`sudo apt install nftables`), then run `maef doctor --containers`. |
| `maef lint` warns `Model profile not found` for an example experiment | `maef init` writes only `local-default`. Copy `examples/model-profiles/openrouter.yaml` to `model-profiles/` or run `maef init --backend openrouter`. `maef lint --strict` makes this an error. |
| The model call fails with a connection error | The model server is not running, or the profile's URL is wrong. |
| The run has no transcript | The worker was not started with `MAEF_RECORD_TRANSCRIPT=1`; transcripts are opt-in. |

The API and worker print to their terminals; a run's own events are in the ledger
(`maef events <run_id>`).

## Where to learn more

| Read this | To learn |
|---|---|
| [RUNNING.md](RUNNING.md) | Every setup option: models, containers, Postgres, S3, tokens, TUI, Claude Code |
| [WORKING.md](WORKING.md) | Running agents and experiments from the CLI in detail: specs, variants, splits, reports |
| [TASKS.md](TASKS.md) | Your own task suites, and importing a table or an Inspect AI task |
| [COOKBOOK.md](COOKBOOK.md) | Worked examples, one per question |
| [ARCHITECTURE.md](ARCHITECTURE.md) | How the pieces fit together, with diagrams |
| [SECURITY.md](SECURITY.md) | What is protected, how, and the known gaps |
| [BUDGETS_OBSERVABILITY.md](BUDGETS_OBSERVABILITY.md) | Token budgets, traces and metrics |
| [STATISTICS.md](STATISTICS.md) | How arms are compared, and power |
| [ANALYSIS.md](ANALYSIS.md) | Runs as a pandas table, and the report's effect recomputed |
| [FAQ.md](FAQ.md) | Cost, privacy, offline use, Windows, repeats, `within_noise` |
| [BENCHMARKS.md](BENCHMARKS.md) | Task families, hidden grading and the TDD trace |
| [HARNESSES.md](HARNESSES.md) | Running other agent frameworks inside MAEF |
| [../packages/contracts/CONTRACTS.md](contracts.md) | Exact file and API formats |
