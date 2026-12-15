# Onboarding audit (U.1)

Date: 2026-12-15. Commit audited: `fa13bcc` (main). Machine: Linux, uv 0.13.7 with a warm cache, Docker 29 (rootful),
Podman 5.7 (installed, container networking broken), no Ollama, no LM Studio, no Bun. Persona: a data scientist who
knows Python, pip/uv and A/B testing, and has never seen MAEF. No paid model call was made and no credential was read.

## 1. Summary

| Measure | Result |
|---|---|
| Time to first agent run, following README "Quick start" literally | **Not reachable.** Needs Ollama or LM Studio installed (not on this machine), or an OpenRouter key. Even with a model, the only documented agent (`research-analyst`) needs a container runtime for its `fetch` tool. |
| Time to first agent run, best path found (fake model, own agent) | About 25 s of command time (`uv sync` 1 s, `init` 1 s, tokens 1 s, API start 4 s, run 1 s). About 20 min of reading code and tests to learn the path. Nothing in README or MANUAL points to it. |
| Time to first experiment with a report, following the docs | **Not reachable** for the documented example (`reasoning-effort.yaml` fails to validate on a fresh project). |
| Time to first experiment with a report, best path found | 9 s for `experiment run` plus 0.5 s for `report`, on the fake model, after scaling `skill-ablation.yaml` down by hand. The report shows `0` pass rate and "insufficient data", so it teaches nothing yet. |
| Blockers | **2** (B1 no model without installing one; B2 starter agent needs a container and fails with an opaque error). |
| Major | 8 (steps 2, 8, 9, 13, 15, 16, 19, 21) |
| Minor / polish | 10 / 2 (steps 1, 3, 5-7, 10, 12, 17, 20, 22) |

Wall-clock numbers come from `/usr/bin/time` and are for a warm uv cache; a cold `uv sync` (452 MB `.venv`) was not
measured. The audit itself took longer than these figures because a test run on the machine held the CPU and
I waited for it before `uv sync`.

## 2. Step log

Severity: B blocker, M major, m minor, p polish.

| # | Command (as a newcomer runs it) | Time | Outcome | Unclear / extra file opened | Sev |
|---|---|---|---|---|---|
| 1 | `git clone` (local) | 0.3 s | ok | README is 189 lines; the Quick start is mid-page after a long pitch | p |
| 2 | Check prerequisites: `uv`, `podman`, `docker`, `ollama`, `make` | 1 s | `ollama: command not found`. `bun` also missing (only needed for TUI). | README says "You need ... a local model server" with links only; no size or time estimate for the 8B model | M |
| 3 | `uv sync` | 0.85 s (warm) | ok; 452 MB `.venv` | The README says "creates .venv and installs the `maef` command", but `maef` is **not on PATH** afterwards. Running the next README line `maef ...` gives `command not found: maef`. The README does mention `uv run maef` two paragraphs later. | m |
| 4 | `ollama pull qwen3:8b` | n/a | `command not found: ollama` | No install step. Cannot continue the literal path. | **B1** |
| 5 | `uv run maef init` | 0.8 s | ok. Writes `model-profiles/local-default.yaml` pointing at `localhost:11434`. Does **not** check that a model server answers. Prints "oci runtime podman" although podman here cannot run containers. | Output "next:" block says `maef api` / `maef worker`; README says `make api` / `make worker`. Two spellings for the same step. | m |
| 6 | `maef admin token create ...` (literal) | 0 s | `command not found: maef` | Needs `uv run` prefix; the `export X=$(maef ...)` lines will export an empty or error string silently | m |
| 7 | `export MAEF_API_TOKEN=$(uv run maef admin token create --name me --scopes read,runs:write)` and the worker line | 0.4 s each | ok. Prints a secret plus a second line "created token ...; it is shown once" (on stderr, so `$(...)` keeps only the secret). | "scopes" never explained; `experiments:write` scope is needed later and the manual never says so | m |
| 8 | `MAEF_EXECUTION_ENABLED=1 MAEF_ALLOW_DIRTY=1 make api` | 4 s | **fails here**: `ERROR: [Errno 98] Address already in use`. `make api` hard-codes port 8000 and `--reload`. | The CLI client defaults to `http://127.0.0.1:8000` (`apps/api/maef_api/client.py:22`). `maef api --port` exists but the README never mentions it. `scripts/run-first-experiment.sh` uses 8765 instead: two defaults in one repo. | M |
| 9 | `make worker` (same shell) | n/a | Connected to *another* program's API on port 8000 and looped `ChannelError` every 2 s with no hint that the port belongs to something else. Stopped by PID. | Error text does not name the URL or the cause (401 vs refused vs wrong service) | M |
| 10 | Workaround: `uv run maef api --port 8765` plus `MAEF_API_URL=http://127.0.0.1:8765`, then `uv run maef worker` | 4 s | ok | Found by running `maef api -h` and reading `client.py` | m |
| 11 | `maef run research-analyst "Summarise what HTTP caching headers do" --wait` | 1.5 s | Run **fails**: `run failed: mcp_unavailable:fetch` (event 4: `run.rejected {"code":"egress_proxy_failed","reason":"mcp_unavailable:fetch"}`). No model was needed to fail. | The manual's troubleshooting table has no row for `mcp_unavailable` or `egress_proxy_failed`. `research-analyst` needs a `fetch` MCP server container, a fact stated nowhere in "First run". The model profile was never even tried. `scripts/check-wheel.sh:70` states "every starter agent needs a container runtime". | **B2** |
| 12 | `maef agents` | 0.4 s | Lists `python-smoke`, `research-analyst`, `tdd-engineer` | No indication which agents need containers or a tool-calling model | m |
| 13 | `maef lint` | 0.4 s | **Reports 3 errors on a fresh project**: `experiments/examples/reasoning-effort*.yaml: ... Model profile not found: openrouter-effort-low` | `maef init` writes only `local-default`. The example profiles live in `examples/model-profiles/` and must be copied by hand. README tells you to run `maef lint` as a sanity check, so a newcomer sees red on minute one. | M |
| 14 | Fake-model path (not in docs): `python3 tests/fake_model.py --port 9911`, edit `model-profiles/local-default.yaml` (`base_url`, `model_id: fake`), add an agent with `tools: [current_time]` copied from `scripts/check-wheel.sh:76-100`, commit it, `maef run wheel-smoke "What time is it?" --wait` | 1 s | **Works**: `task.succeeded`, 310 tokens, output "The time is now (fake) #2." | Found only by grepping `tests/` and `scripts/`. Agent must be committed to git first (agent definitions are pinned by revision). Not mentioned in any user doc. | (fix) |
| 15 | MANUAL "Run an experiment": `maef experiment validate experiments/examples/reasoning-effort.yaml` | 0.4 s | **Fails**: `arms.low.agent: Model profile not found: openrouter-effort-low`, exit 2. Same for `plan` and `estimate`. | Fix needs `cp examples/model-profiles/openrouter-effort-*.yaml model-profiles/`; not written anywhere in MANUAL. Using the first example also means a paid hosted model. | M |
| 16 | `maef experiment validate experiments/examples/skill-ablation.yaml` | 0.4 s | ok: "2 arms, 90 runs; splits: dev 18 runs/1 seeds, validation 18 runs/1 seeds, test 54 runs/3 seeds" | "splits", "dev/validation/test" and "seeds" are undefined at this point. 90 runs is a surprise: 2 arms x 3 noise x 5 seeds x 3 repeats. MANUAL does not show this arithmetic. | M |
| 17 | `maef experiment plan skill-ablation.yaml` | 0.4 s | ok; prints a table `arm seed noise repeat split` and the warning "3 of 5 seeds are in the held-out test split; this use is recorded. Set `split:` to avoid it" | A newcomer cannot tell what "held-out test split" or "this use is recorded" means, or whether it is a problem. Plan is free as promised. | m |
| 18 | `maef experiment estimate skill-ablation.yaml` | 0.4 s | ok: `$0` ("free (local model)"). | Correct, but a newcomer on the fake model also sees "$0 local model", which hides the fact that no real model is used. | p |
| 19 | Scale down (no doc says how): `cp` the spec, set `noise_levels: [0]`, `seeds.count: 1`, `repeats: 1` by editing YAML | 1 min | `plan` now shows 2 runs. | MANUAL says nothing about shrinking. RUNNING.md:446-500 has the splits text but not "how to try it small". The only small spec is `reasoning-effort-pilot.yaml` (6 runs), which needs the OpenRouter profiles (step 15). | M |
| 20 | `maef experiment run mini.yaml --yes` | 8.9 s | **Works** on the fake model: 2 runs, "slots: succeeded 2", `spent: $0.0000`. Needed `MAEF_API_URL`, token with `experiments:write`, API and worker already running. | Output is good. The warning "1 of 1 seeds are in the held-out test split" appears again; the first default seed burns a held-out seed. | m |
| 21 | `maef experiment report <id>` | 0.5 s | Markdown report. All arms identical (`hidden_pass_rate@2 = 0`, tokens 310), every verdict `insufficient_data` ("n=1 instance, need at least 2"). | Column names `hidden_pass_rate@2`, `d_z`, `p_adj`, `verdict`, "instances", "bootstrap" are not explained in the report; "@2" is unexplained. STATISTICS.md (31 KB) is the only explanation. | M |
| 22 | `maef experiment status <id>` | 0.4 s | ok | "test split used 1 times (1 unacknowledged)" appears with no explanation | m |
| 23 | Cleanup: kill API, worker and fake model by process group; check `docker ps -a`, `podman ps -a` | 2 s | No `maef.run` containers left (none were started: the fake runs never touched a sandbox). | | - |

Documentation facts a newcomer needs and does not get (container check):

- README and MANUAL say "Podman (or Docker)". Neither says what happens if the runtime is broken, how to check it
  (`maef` has no `doctor`), or that `MAEF_OCI_RUNTIME=docker` forces Docker. That variable appears only in
  `docs/RUNNING.md:718`, `:823`, `:1033`. `init` printed "oci runtime podman" without testing it.
- `docs/SECURITY.md:47` says the sandbox "refuses a rootful runtime"; `docs/RUNNING.md:881-883` says an end-to-end
  check "was run on rootful Docker" with a special profile. A newcomer with only rootful Docker cannot tell from the
  README whether Docker works.

## 3. Friction table, ranked

| Rank | Sev | Friction | Evidence (step) | Proposed fix | Task |
|---|---|---|---|---|---|
| 1 | B | The Quick start cannot be finished without installing a local model server (several GB) or getting an OpenRouter key. No way to see MAEF work first. | 2, 4 | One command, no key, no container, fake model: `maef demo` runs a tiny agent plus a 2-arm experiment and prints the report. README leads with it. | U.2, U.3 |
| 2 | B | The one agent the docs name (`research-analyst`) fails with `mcp_unavailable:fetch` without a working container runtime. The error does not say "container runtime" or "fetch needs Podman/Docker". | 11, 12 | Quick start uses an agent with no MCP server (ship a `hello`/`time-teller` starter agent, the `wheel-smoke` one). Name the failing requirement in the error text. Add the row to MANUAL troubleshooting. Add `maef doctor` (checks model server, container runtime, port, git). | U.2, U.3, U.6, other: error text for `mcp_unavailable`, `maef doctor` |
| 3 | M | The first documented experiment (`reasoning-effort.yaml`) fails to validate on a fresh project (missing OpenRouter profiles) and `maef lint` shows red right after `init`. | 13, 15 | Make `lint` skip or warn on experiment specs whose profiles are absent; or have `init` copy example profiles; or put runnable examples that use only `local-default` in the cookbook. MANUAL: say "copy the example profiles first" and mark the example as paid. | U.5, U.3, other: lint behaviour |
| 4 | M | No guidance on running a small experiment. Newcomer must hand-edit YAML to find the 2-run version. 90 runs is the default scale. | 16, 19 | Ship `experiments/examples/hello-ab.yaml` (2 arms, 1 seed, 1 repeat, fake or local model). Add flags `--seeds N --repeats N` to `plan`/`run`, or a documented `--smoke` mode. Show the run-count arithmetic in the manual. | U.2, U.5, other: CLI flags |
| 5 | M | Report is unreadable without STATISTICS.md. `@2`, `d_z`, `p_adj`, `verdict`, "instance", "held-out test split" are not explained in the report. First report is all zeros. | 17, 21, 22 | Add a short "How to read this report" block at the top of the Markdown (3 lines), a glossary link, and a DataFrame export (`report.to_frame()`). The demo must produce a report with a visible difference between arms. | U.4, U.6, U.2 |
| 6 | M | Port 8000 hard-coded in `make api`; worker retries a foreign service silently; two default ports (8000 vs 8765). | 8, 9, 10 | One default port everywhere; `make api PORT=...`; worker logs the URL and HTTP status on `ChannelError`. Troubleshooting row "address already in use". | U.3, U.6, other: worker log text |
| 7 | M | No model path without installing something. Docs list `openrouter` as the no-install option but it sends prompts out and needs a key. Local fake model exists in `tests/` and is not documented. | 2, 14 | Document `python tests/fake_model.py` (or better, ship it in the package as `maef demo`'s model) in the Quick start as "no model yet?". | U.2, U.3 |
| 8 | M | The Quick start has about 8 manual steps across 2-3 terminals, 3 environment variables, an exported secret, and two long-running processes. | 3, 6, 7, 8, 10 | `maef dev` (API + worker in one process) or `maef up`; `maef init` writes the tokens to a `.env` the CLI reads automatically. `maef demo` hides all of it. | U.2, U.3, other: single-process dev mode |
| 9 | m | `maef` not on PATH after `uv sync`; docs use bare `maef` in code blocks. | 3, 6 | Write `uv run maef` in the Quick start blocks, or say `source .venv/bin/activate` once, or promote `uv tool install .`. | U.3 |
| 10 | m | Jargon is used before it is defined (see section 5): arm, seed, noise, repeat, split, harness, MCP, egress, ledger, digest. The "ideas you need" table in MANUAL sits after "First run" and has no experiment terms. | steps 16-22 | A one-page Concepts page, linked from the first screen, with an experiment diagram: arm -> task instance (seed + noise) -> run -> metric -> comparison. | U.4 |
| 11 | m | README opens with a quote and a long feature list before the first command. Quick start is at line 27, feature list at line 98, 20 doc links in a table. | 1 | Short README: what it is (2 sentences), `maef demo`, "next steps" links (5, not 20). Move the rest to docs. | U.3 |
| 12 | m | `init` output (`maef api`) and README (`make api`) disagree; `init` prints "oci runtime podman" without testing. | 5 | Make both say the same; have `init` run a 1-second runtime check and print "podman: not working, set MAEF_OCI_RUNTIME=docker". | U.3, other: init check |
| 13 | m | Token scopes: the Quick start token lacks `experiments:write`; the experiment commands fail with 403 later. (Not hit because I created a wider token; the manual shows only `read,runs:write`.) | 7 | Quick start token gets `read,runs:write,experiments:write`, or `init` creates a dev token with all scopes. Confirm with a test. | U.3, U.6 |
| 14 | m | Held-out test split is consumed by default (seed 1 is a `test` seed for bowling). Newcomer burns it on the first try. | 17, 20, 22 | In demo and examples set `split: dev`. Explain the split in Concepts. | U.4, U.5 |
| 15 | m | No place says what a run costs in time, disk or tokens on a local 8B model. | 2 | Add one line to the Quick start ("about 2 minutes on a laptop GPU, 6 GB download"). Needs real measurement on a machine with Ollama. | U.3 |
| 16 | p | `estimate` says `$0 (local model)` for the fake model. | 18 | Print `fake model` when the profile base_url is the demo server. | U.2 |
| 17 | p | Docs reference unimplemented or "proposed" features in the main table (TRACKING, AGENTS_AS_CODE, HER_BENCH, HARNESS_SENSITIVITY) next to usable ones. | 1 | Split the README table into "Use" and "Design notes". | U.3 |
| 18 | p | MANUAL and README duplicate the Quick start and the terms table (two copies to keep in sync). | 1 | One source; README links to it. | U.3 |
| 19 | p | No troubleshooting for podman networking, rootful Docker, address in use, `mcp_unavailable`. | 8, 11 | Add rows. | U.6 |
| 20 | p | No notebook or DataFrame path: the only result formats are Markdown and `get <digest>`. A data scientist wants `pandas`. | 21 | `maef experiment export <id> --csv` or `Experiment.load(id).runs` DataFrame; a notebook that uses it. | U.6 |

Not verified: Windows/macOS behaviour, TUI (`bun` missing), the `uv tool install .` route, cold-cache `uv sync` time,
real local-model quality, and friction 13 (403) was reasoned from the scope list, not reproduced.

## 4. Raw material for U.2 (`maef demo`)

Shortest path to a no-network demo, proven by hand in steps 14-21: **fake model server + `local-default` profile
pointing at it + an agent that needs no MCP server and no sandbox + API + worker + 2-arm experiment.** Everything
below exists today; `maef demo` has to bundle it into the installed package, because `tests/` is not shipped in the
wheel (the wheel check runs `tests/fake_model.py` from the repo).

### Fake model adapters

| What | Where | Notes |
|---|---|---|
| Standalone fake OpenAI-compatible HTTP server | `tests/fake_model.py:104-140` (`FakeModelServer`, `make_server` at `:117`, CLI `main` at `:124`, `python tests/fake_model.py --port 9911`) | Turn 1 asks for tool `current_time`; turn 2 answers "The time is now (fake) #N." with fixed `usage` (100+20 then 160+30 tokens). Stdlib only. Reply content never depends on the prompt, so every arm scores the same. `served` fields and `reject` hook let tests vary the reply. |
| Same server in the release smoke check | `scripts/check-wheel.sh:58-60`, agent at `:76-100`, run at `:131` | Complete working recipe: `init --model-id fake --base-url ...`, add `wheel-smoke` agent, commit, API, worker, `maef run`. |
| In-process fake model object | `tests/conftest.py:64-77` (`FakeAdapter`, `converse()` returns `ModelResponse("Final answer.", (), "end_turn", 100, 10)`) | No HTTP. Pluggable via `Worker(channel, lambda profile: adapter, ...)`. Also a second `FakeAdapter` at `tests/test_worker.py:28`. |
| Fake decision adapter | `apps/api/maef_api/adapters/decision.py:274` (`FakeDecisionAdapter`) | The only fake that lives inside the package. Only for `maef decide`. |
| Worker adapter seam | `apps/api/maef_api/worker.py:76-91` (`default_adapter_factory`) | Picks adapter by `api_dialect`; adding a `fake` dialect or env switch is one `if`. Dialects are validated at `apps/api/maef_api/models.py:15` and `:154`. |

### In-process API and worker fixtures

| What | Where |
|---|---|
| Real FastAPI app over an in-process transport, tmp ledger, tmp blob store, worker driven by hand (`finish_queued()` runs one queued run on the calling thread) | `tests/conftest.py:101-147` (`live_api`), `LiveApi` at `:79` |
| Transport that skips the network | `apps/api/maef_api/client.py` `AsgiTransport` (imported at `tests/conftest.py:111`) |
| Whole experiment driven in one process: `Fake(live_api, root, spec_path)` with `drain()` standing in for the worker loop and a fake grader | `tests/test_experiment_cli.py:40-65` |
| The committed first experiment run end to end on the fake model, in-process (copies `agents`, `sandbox-profiles`, `experiments`, writes free profiles, sets `tools = [read_agent_file]` so no sandbox is needed, seeds 2, repeats 1) | `tests/test_first_experiment.py:23-52` (fixture), `:70-83` (test) |
| Recorded runs for report tests (no execution at all): `tdd_success`, `non_tdd`, `budget_ended`, `infra_loss`, `no_transcript` | `tests/run_fixtures.py:14-28`, data in `tests/fixtures/runs/` |

### Tiny task families

| What | Where |
|---|---|
| `bowling` (scored by hidden tests, seeded noise 0-2) and `settings` | `apps/api/maef_api/bench/families/__init__.py:5`; `bowling.py:136-150` (`sample(seed, noise)`) |
| Grading needs a container; the demo must use the fake grader, like `Fake.grader` in `tests/test_experiment_cli.py:52` | |
| No family is "tiny and container-free". A demo family such as "arithmetic with a noisy template" is new work. |

### Proposed shape of `maef demo`

1. Start `FakeModelServer` on a free port in a thread (moved into `maef_api` so the wheel has it).
2. Create a temp project (`init`), write `local-default` for the fake, copy a no-MCP starter agent with a variant
   (`@terse`) so there are two arms.
3. Make the fake model **react to the arm**: for example answer correctly or not depending on a word in the system
   prompt, with seeded noise. Otherwise the report is all zeros (step 21) and teaches nothing.
4. Start API and worker in-process (reuse `live_api`'s wiring from `tests/conftest.py:101-147`, minus monkeypatching).
5. Run a 2-arm, 1-split (`dev`), 3-seed experiment, print the Markdown report, then print "to run it for real, change
   `model_profile` to ..." and the path of the temp project to keep.
6. No Docker or Podman, no key, no network, under 30 seconds.

## 5. Jargon used before it is defined

Order is by first appearance in README, then MANUAL. "Defined" means a sentence a newcomer can read in place.

| Term | First seen | Defined where |
|---|---|---|
| tool calling | README:7 (model line), MANUAL "Get a model" | never in README or MANUAL |
| token budget, tokens | README "records ... tokens spent" | MANUAL table, after First run, one line |
| append-only log | README "What it does" | never |
| Podman / OCI runtime / rootless | README Quick start | never; SECURITY.md only |
| container sandbox | README intro | MANUAL table (after First run) |
| WSL2 | README Quick start | never |
| profile (model profile) | README Quick start step "local model profile" | README table (below the Quick start) |
| sha256 fingerprint, digest | README table row "Results folder" | "Artifact" row, partly |
| ledger | `maef init` output | never in README/MANUAL ("log of every run" in a table) |
| API token, scopes (`read,runs:write`) | README Quick start | never |
| worker credential | README Quick start | MANUAL Troubleshooting only |
| `MAEF_EXECUTION_ENABLED`, `MAEF_ALLOW_DIRTY` ("dirty") | README Quick start | MANUAL step 4, one line each; "dirty" never explained |
| MCP server | README intro | table, after First run |
| egress / egress proxy / allowlist | README "What it can do", `egress_proxy_failed` error | SECURITY.md only |
| pinned (by git revision), definition digest | README principle 2 | never in a user-facing sentence |
| harness | MANUAL table (last row) | one line; HARNESSES.md |
| decision models (Jev, Clef) | README features | DECISION_MODELS.md only |
| SSE (server-sent events) | README features | never |
| OpenTelemetry, Prometheus | README features | BUDGETS_OBSERVABILITY.md |
| arm | MANUAL "Run an experiment" | never in MANUAL |
| seed | experiment YAML, `plan` output | never in MANUAL (RUNNING.md splits only) |
| noise, noise level | `skill-ablation.yaml`, `bench variant --noise 2` | BENCHMARKS.md |
| repeat | experiment YAML | never |
| task family (bowling) | experiment YAML | BENCHMARKS.md |
| hidden test / hidden_pass_rate | MANUAL "Run an experiment" | BENCHMARKS.md |
| split (dev / validation / test), held-out, "use is recorded" | `plan` and `validate` output | RUNNING.md:446-500 |
| instance, paired comparison, bootstrap CI, d_z, p_adj, verdict, insufficient_data | `report` output | STATISTICS.md |
| `@2` suffix on metrics | `report` output | never found |
| power (`experiment power`, "effect") | MANUAL | STATISTICS.md |
| attribute (`experiment attribute`) | MANUAL | STATISTICS.md |
| ceiling_usd, worst-case reservation, `budget_exhausted` | spec YAML, MANUAL Troubleshooting | BUDGETS_OBSERVABILITY.md |
| draft (`maef draft`), authoring | MANUAL | one line |
| `agent@variant` (e.g. `tdd-engineer@no-python-skill`) | experiment YAML | never found in user docs |
| skill (as in "python-sandbox skill") | MANUAL, YAML | COMPONENTS.md only |
| TDD (test-driven development) | README, agent name | BENCHMARKS.md |
| `fixed: [...]` list in the spec | experiment YAML | never |
