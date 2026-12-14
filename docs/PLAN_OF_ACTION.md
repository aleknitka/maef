# Plan of action

Draft, 2026-11-26; status updated 2026-12-13. How we carry out [ROADMAP.md](ROADMAP.md). Each phase there becomes a
list of work packages here; each package has an aim, the work, the files it touches and the check that closes it.
Readiness findings from the 2026-11-25 review keep their numbers (R1–R10).

Status markers: **(done)** means implemented and merged to `main`; **(in progress)** means in development, not merged.
A package without a marker is planned. The status comes from the board. Phase 0 and 1 rows have no markers, since the
board does not track them; CHANGELOG records their work. For the planned streams (T, O, A and H.7), the "Closed when"
text is a proposal that the design will set again. "tbd" in the Size or Files column means it has not been estimated yet.

## Overall aims

1. **Trustworthy measurement.** A difference between two arms comes from the factor under test, not from lost runs,
   accounting errors, unrecorded settings or provider routing.
2. **Repeatable experiments.** One spec file and one command produce an experiment; its exported record lets someone
   else rerun it and reach the same conclusion within the reported intervals.
3. **Reusable specialists.** The winning arm becomes a released agent that runs from a clean install and carries a
   link to the evidence that it won.
4. **A codebase others can build on.** uv, ruff and ty clean; CI green on Linux and macOS; docs say only what the
   code does.

## How we work

- **One package, one branch, one or more commits.** Every package ends with tests passing and a commit. Branches merge
  into `main` once their check passes.
- **Delegation:** Sonnet implements, Haiku writes tests and does simple tasks; Opus plans, reviews and runs the checks.
- **Tests first** for every fix from the readiness review: the failing check from the review becomes a test before the
  code changes (property test, chaos script, PoC).
- **No paid model calls** until phase 3. Phases 0–2 are checked against the fake OpenAI-compatible model
  written for the readiness review and moved into `tests/` in package 0.4. Any paid run gets a cost estimate and your go-ahead first.
- **AWS stays ephemeral:** only through `scripts/aws-bench/run.sh`, which deletes everything it creates.
- Sizes: S = under half a day, M = 1–2 days, L = 3–5 days.

## Phase 0: Tooling and CI

**Aim:** anyone can clone or install MAEF, run the checks, and trust that CI means what it says.

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| 0.1 | uv | `uv.lock`; `[dependency-groups] dev` instead of the `dev` extra; Makefile targets use `uv run`; README, `RUNNING.md`, `BENCHMARKS.md`, `scripts/aws-bench/vm-setup.sh` switched from pip/venv | `pyproject.toml`, `uv.lock`, `Makefile`, docs, scripts | S | `uv sync && uv run pytest` passes from a fresh clone; no `pip install` or `venv` left in docs or scripts |
| 0.2 | ruff | `[tool.ruff]` rules (E, F, I, B, UP, S, BLE at least), format the code in one commit, fix or justify remaining findings | `pyproject.toml`, all Python | S | `ruff check` and `ruff format --check` clean |
| 0.3 | ty | `[tool.ty]` config, fix type errors, per-module ignores only with a comment | `pyproject.toml`, Python | M | `ty check` clean, or remaining errors listed as known false positives of the preview release |
| 0.4 | Test selection and fixtures | `addopts = -m "not oci and not pg and not s3"`; Postgres and S3 fixtures remove their containers, including on failure; move the fake model, chaos and property tests from the review into `tests/` | `pyproject.toml`, `tests/conftest.py`, new tests | S | `uv run pytest` runs unit tests only; no containers left after `make test-pg test-s3` |
| 0.5 | Egress proxy on WSL2 | Find why `test_allowlisted_host_connects_through_proxy_only` gets an empty reply here; fix the code or the test | `egress_proxy.py`, `tests/test_*proxy*` | M | the OCI suite passes on WSL2 and in CI |
| 0.6 | CI | GitHub Actions: ruff, ty, unit tests (ubuntu, macOS; Python 3.11 and 3.12), OCI/pg/s3 suites (ubuntu), Studio and TUI tests, `pip-audit` | `.github/workflows/ci.yml` | M | CI green on a pull request |
| 0.7 | Package (R5) | Agents, profiles and schemas found from a project folder (`MAEF_HOME`, else the current directory, else bundled examples) instead of `parents[3]`; failing commands exit non-zero; LICENSE, metadata, `maef --version`, CHANGELOG | `registry.py`, `cli.py`, `localsetup.py`, `pyproject.toml` | M | `uv build`, then `uv tool install dist/*.whl` in an empty folder: `maef init`, `lint` and a fake-model `run` succeed; `twine check` clean |
| 0.8 | Release | Tag `v0.1.0` after 0.1–0.7 | — | S | tag pushed, CHANGELOG entry |

Detailed steps: [M1_PLAN.md](M1_PLAN.md).

## Phase 1: Runs you can trust

**Aim:** no run is lost, cut short or charged wrongly for reasons unrelated to the agent, and every run ending says
whose fault it was.

Status: R1, R2, R3, R4 and R7 are recorded as fixed under CHANGELOG [Unreleased]. Rows are not marked.

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| 1.1 | Token accounting (R1) | Bound `tokens_used` by the reservation (reject above it, with an event); charge max(recorded, reported) on finish and on lease expiry; tests that kill the admission-check mutants; account period reset command; optional USD cap from reported cost | `main.py`, `ledger.py`, `_sql_*.py`, `cli.py`, tests | M | property test with over-reporting passes on SQLite and Postgres; the ledger.py:216-217 mutants are killed; chaos F4 rejected |
| 1.2 | Worker resilience (R2) | Retry sends with backoff until the lease deadline, heartbeating meanwhile; on loss charge recorded usage; artifact-write failures end the run as an infrastructure loss | `worker.py`, `ledger.py` | M | chaos: 30 s API outage leaves the run `succeeded`; killed worker charged about its recorded usage |
| 1.3 | Sandbox output cap (R4) | Read stdout/stderr as streams with a byte cap; stop the command on overflow; report `truncated` | `sandbox.py`, `tools.py` | S | `yes` in the sandbox returns a capped result; worker memory stays under 200 MB |
| 1.4 | Run endings | Split terminal reasons into agent outcomes and infrastructure losses (`worker_lost`, `provider_error`, `sandbox_error`, `artifact_error`); put the class in the run record and the report | `models.py`, `harness.py`, `worker.py`, `bench/report.py`, contracts | S | every terminal reason maps to exactly one class; reports show losses separately |
| 1.5 | Gateway escaping (R3) | Per-call random delimiter; neutralise closing tags inside agent output | `gateway.py`, tests | S | output containing `</maef-result>` stays inside the block |
| 1.6 | Credentials and fetch (R7) | Worker only resolves allowlisted `env:` names; fetch MCP ships with an explicit host list instead of `*` | `worker.py`, `credentials.py`, `mcp-servers/` | S | a lease naming an unlisted variable is refused; fetch to an unlisted host is blocked |
| 1.7 | Docs match code (R7) | Rewrite the claims in `SECURITY.md` and `BUDGETS_OBSERVABILITY.md` that the code does not meet; describe the DNS-rebinding gap or close it by connecting to the vetted IP | `docs/`, `egress.py` | S | the docs-vs-code table from the review has no mismatches |

## Phase 2: Record every condition, and make them configurable

**Aim:** everything that could change a run is written into its manifest, and every such thing can be set on purpose.

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| 2.1 | Run manifest (done) | Schema and builder: request settings, tool definitions, rendered prompt and first message, model requested and served (provider, version, route), harness commit, image digest, sandbox profile, host and runtime versions; stored as an artifact and digested into the run record | new `manifest.py`, `harness.py`, adapters, `schemas/`, contracts | M | a changed setting always changes the manifest digest; two fake-model runs with the same inputs have the same digest |
| 2.2 | Served-model capture (done) | Adapters record what the provider reports (OpenRouter `provider`, model id, system fingerprint) per turn | `adapters/*.py` | S | fake-model tests assert the fields; recorded in the transcript |
| 2.3 | Provider pinning (done) | Endpoint profile option for OpenRouter provider order and no fallbacks; a run fails as an infrastructure loss if served by an unpinned provider | `models.py`, `adapters/openai_compatible.py` | S | request body carries the pin; mismatch is detected |
| 2.4 | Model settings per agent (done) | `runtime.model` (`reasoning_effort`, `temperature`, `top_p`, `seed`, `max_output_tokens`, plus a free-form `extra` map) set by the user; nothing is fixed by MAEF. A setting is sent only when set; the manifest records what was sent and what the provider accepted, ignored or rejected (many current APIs refuse temperature or seed for reasoning models); a rejected setting fails the run as a configuration error unless the agent marks it `optional` | `models.py`, `definitions.py`, adapters | M | fake-model tests: unset settings are not sent; a rejected setting is recorded and handled as configured |
| 2.5 | Skills mode and tool settings (done) | `skills_mode: inline | on_demand`; per-agent command timeout and result size within the global limits | `models.py`, `harness.py`, `tools.py` | S | inline mode puts the pinned skill bytes in the system prompt; limits appear in the manifest |
| 2.6 | Variants (done) | `variants:` in `agent.yaml`, selected with `agent@variant`; each variant has its own digest; lint checks them | `models.py`, `definitions.py`, `lint.py`, `cli.py`, API | M | `agent@a` and `agent@b` pin different digests; unknown variants refused |
| 2.7 | Render (done) | `maef agent render <agent>[@variant]` prints the system prompt, first message, tool definitions and model settings | `cli.py`, `definitions.py` | S | output is byte-identical to the first request the fake model receives |
| 2.8 | Replay | `maef bench replay <run>`: turn-by-turn view from events and transcript | `cli.py`, `bench/` | S | replays the recorded AWS runs in `docs/bench-runs/` |
| 2.9 | Plugins as a pinned factor | Plugin versions pinned by digest and settable per arm, as a factor in the experiment spec. Waits on A.1 | tbd (after A.1) | tbd | proposed: two arms that differ only in plugin version have different manifest digests |

## Phase 3: Experiments

**Aim:** one spec, one command, a complete and fair set of runs.

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| 3.1 | Spec (done) | YAML schema: question, arms (variants, overrides, or a different harness), fixed factors, task family, noise levels, seeds, repeats, metrics, per-run budget, experiment spending ceiling; lint | `schemas/`, new `experiments/spec.py`, `lint.py` | M | invalid specs refused with a clear message; arms must differ in at least one factor |
| 3.2 | Store (done) | Experiments and their runs in the ledger (experiment id, arm, seed, repeat on each run) on SQLite and Postgres | `ledger.py`, `_sql_*.py` | M | same suite passes on both databases |
| 3.3 | Scheduler (done) | Expand the spec, shuffle with a recorded seed, interleave arms, re-run infrastructure losses up to a limit, resume after a stop | new `experiments/run.py` | M | stopped and resumed experiment ends with exactly the spec's run list |
| 3.4 | Cost guard (done) | Estimate from the model's prices and past runs; confirm before starting; stop at the ceiling | `experiments/run.py`, `cli.py` | S | a fake-model experiment stops at a low ceiling |
| 3.5 | CLI and API (done) | `maef experiment run | status | report | list | stop`; API routes | `cli.py`, `main.py` | M | a two-arm fake-model experiment runs end to end |
| 3.5b | TUI experiments view | List and inspect experiments and their runs in the terminal interface | `apps/tui` | tbd | proposed: the TUI shows the experiments that `maef experiment list` shows, with the same status |
| 3.6 | External harness arms (in progress) | A model proxy all harnesses must use (budget, tokens, transcript), a harness seam (`runtime.harness`), and adapters for **LangChain Deep Agents** and **AWS Strands Agents** running inside the sandbox. H.1 and H.2 are done; the packages are H.1–H.7 in the [Harness arms](#harness-arms-h) section and in [HARNESSES.md](HARNESSES.md). H.1–H.4 can start after phase 1, alongside phase 2 | `apps/api/maef_api/proxy.py`, `worker.py`, new `harnesses/` | L | the same experiment runs under MAEF's loop, Deep Agents and Strands, with comparable manifests and metrics |
| 3.7 | First real experiment (in progress) | `reasoning_effort` low vs medium on Inkling 2 mini, 5 seeds × 3 repeats (about $0.50; needs your go-ahead). Blocked on a sandbox runtime decision | `experiments/` example spec | S | report published in `docs/experiments/` |

## Phase 4: Measurement and statistics

**Aim:** every number in a report has a versioned definition and an honest interval.

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| 4.1 | Metric registry (done) | Metric name, version, group and function; reports list metric versions; re-score command | new `metrics_registry.py` (name to settle against existing `metrics.py`), `bench/report.py` | M | changing a metric version re-scores old runs without re-running |
| 4.2 | Metrics (done) | outcome (hidden pass rate, by noise level), process (test-first, cycle size, 0-test runs neither red nor green), efficiency (tokens, reasoning share, cost, turns, wall time, latency), safety (blocked commands, network attempts, budget hits) | `bench/trace.py`, registry | M | each metric has a test on a recorded run |
| 4.3 | Statistics (done) | Paired-by-seed differences, bootstrap intervals, effect sizes, spread across repeats; "within noise" stated when the interval covers zero | new `experiments/stats.py` | M | checked against a hand-computed example and scipy on synthetic data |
| 4.4 | Report (done) | Markdown and JSON experiment report: per-arm table, paired differences, losses, cost | `experiments/report.py` | S | the phase 3.7 experiment re-reported with intervals |
| 4.5 | Second task family | A family unlike bowling (for example a text-parsing or refactoring task) with noise and hidden cases | `bench/families/` | L | 45 hidden cases, noise levels 0–2, grader tests |
| 4.6 | Factorial designs and factor attribution (done) | Cross factors in one experiment spec; report each factor's effect and its interval. Merged; runs carry overrides since maef#495 | done | done | a fake-model 2×2 experiment runs end to end and reports an effect and an interval for each factor |
| 4.7 | Power and sample-size planner | Work out the runs a question needs, from an effect size and the noise in past runs; shown before an experiment starts | tbd | tbd | proposed: the planner's run count matches a hand-computed case |
| 4.8 | Held-out seed splits (done, maef#450) | `dev`, `validation` and `test` seed splits declared in the spec; splits do not overlap; the report shows each split (builds on the per-split comparisons in 4.4) | `experiments/spec.py`, `experiments/report.py` | tbd | proposed: a spec with one seed in two splits is refused |

## Phase 5: FAIR records

**Aim:** an experiment can be found, opened, understood and rerun by someone else.

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| 5.1 | Export (done, maef#465) | `maef experiment export` writes a bundle: spec, manifests, events, transcripts, artifacts, metrics, report | new `experiments/export.py` | M | bundle opens without MAEF (plain files, documented layout) |
| 5.2 | RO-Crate and PROV (done, maef#469) | `ro-crate-metadata.json` with PROV relations (spec → runs → metrics → report); licence and citation metadata | `experiments/export.py` | M | passes an RO-Crate validator |
| 5.3 | Traces | OTel export follows the GenAI semantic conventions. Tracked with the MLflow stream (T.2) | `otel.py` | S | attribute names match the conventions; tested |
| 5.4 | Index (done, maef#453) | Search experiments and runs by agent, model, task family, metric and date (CLI and API) | `search.py`, `ledger.py`, `cli.py`, `main.py` | S | queries return the expected experiments |
| 5.5 | Rerun | `maef experiment rerun <bundle>` reproduces the experiment from the bundle | `experiments/` | M | the phase 3.7 bundle rerun on a fresh AWS machine reaches the same conclusion within intervals (paid; needs go-ahead) |

## Phase 6: From experiment to specialist

**Aim:** the best agent found by experiment is released, runnable anywhere, and protected against regressions.

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| 6.1 | Promote | `maef agent promote <experiment> <arm>`: writes the arm as the agent's released revision, git tag, link to the experiment record | `cli.py`, `drafts.py`, `gitrepo.py` | M | tag points at the arm's digest; release notes link the record |
| 6.2 | Specialist bundle | Package a released agent (definition, skills, pinned profiles and image digests) and run it on another install | new `bundle.py`, `cli.py` | M | bundle runs from a clean `uv tool install` |
| 6.3 | Regression gate | A new revision must not do worse than the released one on its experiment's metrics (within intervals) | `experiments/`, `cli.py` | M | a deliberately worse revision is refused |
| 6.4 | Unattended hardening (R8, done, maef#460) | Token expiry and rate limits; re-check tokens on open event streams; bounded audit rows for rejected requests; strict Bearer parsing; https away from localhost | `auth.py`, `main.py`, `ledger.py` | M | auth mutation score at least 80%; the flood PoC stays bounded |

## Later (not scheduled)

R9 (SSE capacity, shutdown, pagination, Postgres pool), R10 (readiness check, backups, schema version, DB file mode,
worker container labels), remote workers (backend step 13), decision models (backend step 9). They move up if MAEF
becomes a shared lab.

## Streams outside the phase order

These streams cut across the phases. Their status and aims are in [ROADMAP.md](ROADMAP.md), "Streams".

### Experiment tracking with MLflow (T)

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| T.1 | Design: MAEF ↔ MLflow mapping | A design note mapping experiments, arms, runs, metrics, traces and artifacts onto MLflow's objects. No code | `docs/` (design note) | tbd | proposed: the owner approves the note |
| T.2 | Traces to MLflow over OTLP | Export run traces through `otel.py` to an MLflow OTLP endpoint | `otel.py` | tbd | proposed: a fake-model run's trace is visible in a local MLflow server |
| T.3 | Log experiments to MLflow | Log an experiment's spec, runs, metrics and report to MLflow, as the T.1 design maps | `experiments/` | tbd | proposed: a finished experiment's metric values in MLflow match `maef experiment report` |

### Harness arms (H)

Packages H.1 to H.6 are described in [HARNESSES.md](HARNESSES.md), which has the full Work and Closed when text.

| # | Package | Work | Size | Closed when |
|---|---|---|---|---|
| H.1 | Model proxy (done) | OpenAI-compatible `/v1/chat/completions` (streaming and not) over `ModelAdapter`, run-scoped key, budget enforcement, transcript and token events like the MAEF loop; reachable only on the run's internal network | M | MAEF's own loop can run through the proxy with identical events and token counts (tested with the fake model) |
| H.2 | Harness seam (done) | `runtime.harness` and `harness_options` in the schema and lint; the worker provisions a harness container, writes `/maef/run.json`, mounts skills read-only, collects outputs, maps exit status; manifest fields | M | a stub harness image (a 20-line script calling the proxy) completes a run end to end. Verified on rootful docker |
| H.3 | Deep Agents adapter | `harnesses/deepagents/`: locked dependencies, image pinned by digest, `maef-harness-run` mapping the table in HARNESSES.md | M | `tdd-engineer` with `harness: deepagents` runs on the fake model; the TDD trace reads its transcript |
| H.4 | Strands adapter | `harnesses/strands/`: same for `strands-agents[openai]` | M | same check with `harness: strands` |
| H.5 | MCP for external harnesses (done, maef#452) | connect both adapters to MAEF's MCP containers on the internal network, through the worker's `/mcp/<id>` endpoint | S | `research-analyst` runs under each harness with the fetch MCP behind the allowlist. Tested with an OCI test per harness on a stdlib test MCP server; the live fetch run is not done (needs internet and a model) |
| H.6 | Fair comparison: spec and fake-model run done (maef#467); paid run pending | an experiment spec with three arms (maef, deepagents, strands), same model and seeds; report per harness | S | the spec lints and runs on the fake model: done. The paid run needs your go-ahead (expected about $0.45 for the full run, $3.78 worst case) |
| H.7 | Claude Code and Codex CLI as harness arms | Run the Claude Code and Codex CLI harnesses as arms, through the same model proxy and sandbox | tbd | proposed: an arm with each CLI harness completes a run on the fake model through the proxy |

### Optimiser loop (O)

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| O.1 | Automatic improvement loop | An agent proposes a variant of an agent; MAEF tests it against the current version in an experiment; the variant is kept only if it wins beyond noise. Waits on 4.6, 4.8 and 6.3 | tbd | tbd | proposed: a variant that does not win beyond noise is not kept; a kept variant links its experiment record and passes the regression gate |

### Agents as code (A)

Pending the owner's approval of the A.0 design. The "Closed when" text is a proposal until then.

| # | Package | Work | Files | Size | Closed when |
|---|---|---|---|---|---|
| A.0 | Design | Design note for the component model, the lock file, state and the OCI layout. Owner approves it before A.1 starts | `docs/` (design note) | tbd | the owner approves the design note |
| A.1 | Component model | Versioned skills, prompts, plugins, MCP servers and profiles, each with a digest | tbd | tbd | proposed: a component's digest changes when its content changes |
| A.2 | `maef.lock` | A lock file that pins each component's version and digest | tbd | tbd | proposed: the lock file gives the same digests on a clean checkout |
| A.3 | `maef plan`, `maef apply`, `maef state` | Plan, apply and state for components, in the Terraform style | tbd | tbd | proposed: after apply, plan shows no changes |
| A.4 | OCI artifacts via ORAS | Publish and pull components as OCI artifacts through ORAS, against a local Zot registry | tbd | tbd | proposed: a component pushed to the local registry and pulled elsewhere has the same digest |
| A.5 | Signing and provenance | cosign signatures and in-toto/SLSA provenance on artifacts | tbd | tbd | proposed: an artifact with a bad signature is refused |
| A.6 | Aliases with evidence | An alias such as `@champion` moves only with an experiment record | tbd | tbd | proposed: an alias move without a record is refused |
| A.7 | Container runtime layer | Conformance across podman, docker and nerdctl | tbd | tbd | proposed: the sandbox suite passes on each runtime |
| A.8 | MLflow prompt-registry bridge | Prompt components mirrored to MLflow's prompt registry | tbd | tbd | proposed: a prompt component's digest matches in MLflow |
| A.9 | Enterprise agent catalogue | A catalogue of released agents for an organisation | tbd | tbd | proposed: a released agent is listed with its evidence |

## Order and milestones

```
Phase 0 ──► Phase 1 ──► Phase 2 ──► Phase 3 ──► Phase 4 ──► Phase 5 ──► Phase 6
 0.1–0.4 first        1.1–1.4 before 2.x       3.1–3.5 need 2.1, 2.6   4.1–4.4 need 3.x
 0.5–0.7 in parallel  1.5–1.7 in parallel      2.x mostly in parallel   4.5 can start any time
```

Streams (the dependencies listed on the board; they do not set a timing):

```
T.1 ──► T.2 ──► T.3

A.0 ──► A.1 ──┬──► A.2 ──┐
              │          ▼
              └──► A.4 ──► A.3
                   │
                   ├──► A.5
                   └──► A.6
A.1 ──► 2.9

4.6 + 4.8 + 6.3 ──► O.1

H.1 ──► H.2 ──┬──► H.3 ──┐
              │          ▼
              └──► H.4 ──► H.5 ──► H.6
H.2 ──► H.7
```

| Milestone | After | Shows |
|---|---|---|
| M1 `v0.1.0` | phase 0 | installs cleanly; CI green |
| M2 trustworthy runs | phase 1 | chaos and property checks from the review all pass |
| M3 reproducible runs | phase 2 | manifest digest per run; render and replay |
| M4 first experiment | phases 3 and 4 | a real two-arm experiment with intervals (first paid step) |
| M5 FAIR | phase 5 | an exported bundle rerun elsewhere reaches the same conclusion |
| M6 specialist | phase 6 | a promoted agent runs from a clean install with its evidence |

## Risks

| Risk | Effect | Response |
|---|---|---|
| ty is a preview release | false positives block CI | run it as a warning; list known false positives |
| Provider nondeterminism even with a fixed seed | repeats differ | measure spread with repeats; never compare single runs |
| OpenRouter can't pin every provider | arms served differently | record the served provider per turn; drop or re-run mismatched runs |
| WSL2 differs from CI Linux | proxy and podman issues hidden locally | CI runs the OCI suites; macOS runner for podman machine |
| Paid runs grow with seeds × repeats × arms | cost | cost estimate and ceiling per experiment; your go-ahead before each |

## Decisions

Settled 2026-11-26:

- Licence: free private and business use; the name protected, not renaming of forks (an open-source licence can't
  forbid that). Recommended: Apache-2.0 + NOTICE + TRADEMARKS.md; see [M1_PLAN.md](M1_PLAN.md).
- GitHub Actions: yes, on the free plan; the repository is public, so standard runners are free. CI stays frugal
  (see M1_PLAN.md).
- Model settings: users set them; MAEF fixes nothing and records what was sent and what the provider accepted (2.4).
- Experiments may swap the harness (3.6); the harness is a factor (H.2, implemented).

Still open: the name for NOTICE; the distribution name; the first paid experiment (3.7, about $0.50); the owner's
approval of the A.0 design; the owner's decisions in [HARNESS_SENSITIVITY.md](HARNESS_SENSITIVITY.md) and
[HER_BENCH.md](HER_BENCH.md).
