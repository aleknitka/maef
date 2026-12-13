# Roadmap

Agreed 2026-11-25. Status as of 2026-12-13. This replaces the original engineering slices: most of what they described
is built (see [BACKEND_PLAN.md](BACKEND_PLAN.md) for steps 0–14). The open findings come from the readiness review of
2026-11-25 (commit `a50ff85`); its numbers are kept below as `R1`–`R10`.

Status words used in this file: **implemented** (merged to `main`), **in progress** (in development, not merged) and
**planned** (not started). A "Done when" check marked *proposed* is a plan and may change at design. Package ids match
[PLAN_OF_ACTION.md](PLAN_OF_ACTION.md).

## What MAEF is

**MAEF is a test bed for controlled, repeatable experiments on AI agents.** You change one thing (model, prompt,
skills, tools, settings), keep everything else fixed, run each version in a sealed environment across many seeds,
and measure the result, the way the agent worked, cost and safety. Every experiment is saved as a FAIR record
(Findable, Accessible, Interoperable, Reusable) that someone else can find, check and run again.

It is a data-science project: the aim is to optimise agents (their prompts, skills, tools and model settings) by
experiment rather than by feel.

The experiments have a second output. The agent definitions they produce (instructions, skills, tool grants, model
and sandbox profiles, budgets) are self-contained. **The winning version of an agent can be released and run as a
specialist on its own**, from the `maef` CLI, from Claude Code or Codex through the gateway, or packaged as a bundle,
carrying the evidence that it won. The release and bundle steps are planned (phase 6).

```
define arms ──► experiment (seeds × repeats × arms) ──► sealed runs ──► metrics + statistics ──► FAIR record
                                                                                         │
                                                       promote the winning arm ◄─────────┘
                                                                │
                                                                ▼
                                            released specialist agent (CLI, gateway, bundle)
```

## What already exists

| Need | Built |
|---|---|
| Fixed inputs | agent files pinned by git digest; sandbox images pinned by digest; budget limits per run |
| Sealed environment | podman sandbox: no network, read-only root, all capabilities dropped, memory/CPU/process caps |
| Tasks the agent hasn't memorised | `maef bench` task families with seeded noise; hidden grading cases in a separate container |
| Recording | append-only event log; full transcript (prompts, replies, reasoning, tool calls and results) |
| Measurements | tokens (cached, reasoning), cost, turns, latency, hidden pass rate, TDD trace |
| Experiments | `maef experiment` spec, store, scheduler, cost guard, run/status/report/list/stop; paired statistics |
| Reuse as specialists | worker + leases, MCP tools, artifact store, `maef` CLI and the Claude Code / Codex gateway, TUI |

## Phases

Each phase ends with a check that proves it is done. Phases run in order; items inside a phase can go in parallel.
The status line under each phase says which packages are implemented.

### Phase 0: Tooling and CI

Status: the uv, ruff, ty, CI, packaging and `v0.1.0` work is recorded in CHANGELOG [0.1.0]. R6 (the egress-proxy tests
on WSL2) is not recorded as resolved.

- Move to **uv** (`uv sync`, `uv run`, `uv build`, committed `uv.lock`), **ruff** (lint and format, config in
  `pyproject.toml`) and **ty** (type checking). Update the README, `RUNNING.md` and the Makefile; no `pip install`
  or `venv` instructions left.
- Plain `pytest` runs unit tests only (`addopts = -m "not oci and not pg and not s3"`); container suites run on
  demand. Test fixtures remove the Postgres and S3 containers they start.
- GitHub Actions: ruff, ty, unit tests (Linux and macOS), container suites (Linux), Studio/TUI tests, `pip-audit`.
- Find out why the egress-proxy tests fail on WSL2, so the network allowlist is proven, not assumed (R6).
- A working package (R5): agents, profiles and schemas ship as package data or are found from a project folder;
  failing commands exit non-zero; LICENSE, package metadata, `maef --version`, CHANGELOG, tag `v0.1.0`.

**Done when:** CI is green including the container suites; `uv tool install` of the built wheel in an empty folder
can `init`, `lint` and `run`; `ruff check`, `ruff format --check` and `ty check` are clean.

### Phase 1: Runs you can trust

Status: R1, R2, R3, R4 and R7 are recorded as fixed under CHANGELOG [Unreleased]. They are not in a tagged release yet.

A comparison is only fair if no run is lost, cut short or charged wrongly for reasons that have nothing to do with
the agent.

- **Token accounting (R1):** reject or clamp reported usage above the reservation (with an event); charge the larger
  of recorded and reported usage everywhere, including lease expiry; tests that catch the surviving mutants in the
  admission check; optional period reset and dollar cap.
- **Worker survives API outages (R2):** retry with backoff until the lease deadline while heartbeating; a lost run is
  charged its recorded usage, not the full reservation.
- **Sandbox output cap (R4):** stream command output with a byte limit and stop the command on overflow.
- **Classify every ending:** each run ends as an agent outcome (`succeeded`, `failed`, `budget_exhausted`, …) or an
  infrastructure loss (`worker_lost`, `provider_error`, …). Infrastructure losses are re-run, never scored.
- **Docs match the code (R7):** correct `SECURITY.md` and `BUDGETS_OBSERVABILITY.md`; the fetch MCP gets an
  explicit allowlist instead of `*`; the worker only resolves allowlisted credential names.
- **Gateway escaping (R3):** a per-call random delimiter around agent output, and closing tags inside it neutralised.

**Done when:** the budget property test passes with over-reporting switched on; a 30-second API outage leaves the run
`succeeded`; `yes` in the sandbox returns a capped result with worker memory under 200 MB; agent output containing
`</maef-result>` stays inside the block.

### Phase 2: Record every condition, and make them configurable

Status: implemented are 2.1 run manifest, 2.2 served-model capture, 2.3 provider pinning, 2.4 model settings per agent
(`runtime.model`), 2.5 skills mode and tool limits, 2.6 variants and 2.7 `maef agent render`. Planned are 2.8
`maef bench replay` and 2.9 plugins as a factor (see [Streams](#streams)).

A run can't be reproduced or compared unless everything that could affect it is written down.

- **Run manifest**, saved with every run and covered by its digest:
  - request settings: temperature, top_p, seed, `reasoning_effort`, output-token limit;
  - the exact tool definitions sent to the model, and the rendered system prompt and first message;
  - the model as requested and as served (provider, model version, OpenRouter route);
  - harness commit, sandbox image digest, sandbox profile, host OS, runtime and versions.
- **Provider pinning:** an endpoint profile can fix the provider (for example OpenRouter `provider.order` with
  fallbacks off), so one arm isn't silently served by different hardware.
- **Config composition** (how arms are defined):
  - `maef agent render <agent>[@variant]` prints exactly what the model will receive;
  - `skills_mode: inline | on_demand` (skills put in the prompt, or read with `read_agent_file` as now);
  - `runtime.model` settings (reasoning effort, temperature, output limit) that can only narrow the profile;
  - `variants:` in `agent.yaml`, chosen with `agent@variant`, each with its own digest;
  - per-agent tool settings (command timeout, result size), now fixed at 30 s and 32 KiB.
- `maef bench replay <run>`: a turn-by-turn view of a recorded run (planned, 2.8).

**Done when:** two runs with identical manifests differ only in model randomness, and a changed setting always
changes the manifest digest; `maef agent render` output is byte-identical to the first request the model gets.

### Phase 3: Experiments

Status: implemented are 3.1 experiment spec, 3.2 experiment store, 3.3 scheduler, 3.4 cost guard and 3.5 CLI and API
(`maef experiment run|status|report|list|stop`). 3.5b (TUI experiments view) is planned. 3.6 external harness arms: H.1
and H.2 are implemented, H.3 to H.7 are planned. 3.7 (first real experiment) is in progress and blocked on a sandbox
runtime decision.

- **Experiment spec** (a YAML file in git): the question; the arms (agent variants or overrides); the factors held
  fixed; the task family, noise levels and seeds; repeats per seed; the metrics; the budget per run (the same for
  every arm).
- `maef experiment run | status | report <spec>`: expands the spec into runs, runs them in random, interleaved order
  (so time-of-day or provider load doesn't favour one arm), re-runs infrastructure losses, and can resume after a
  stop.
- Experiments and runs get stable IDs; each run records which experiment, arm, seed and repeat it belongs to.
- Cost estimate and confirmation before an experiment starts, and a hard spending ceiling for the experiment.

**Done when:** a two-arm experiment (for example `reasoning_effort` low vs medium, 5 seeds × 3 repeats) runs end to end
from one command, survives being stopped and resumed, and its run list matches the spec exactly. The real-model
version of this check is package 3.7, which has not been run yet.

### Phase 4: Measurement and statistics

Status: implemented are 4.1 metric registry, 4.2 the four metric groups, 4.3 paired statistics and 4.4 the experiment
report. 4.5 (second task family) is planned. 4.6 (factorial designs and factor attribution) is in progress, not merged.
4.7 (power planner) and 4.8 (held-out seed splits) are planned.

**Aim:** every number in a report has a versioned definition and an honest interval.

- **Metric registry:** each metric has a name, a version and a definition in code; reports state the metric versions
  they used; old runs can be re-scored when a definition changes.
- **Metrics in four groups:**
  - outcome: hidden pass rate, pass rate by noise level (robustness);
  - process: test-first verdict, cycle size, test runs that ran 0 tests counted as neither red nor green;
  - efficiency: tokens, reasoning share, cost, turns, wall time, model latency;
  - safety: blocked commands, network attempts, budget hits, prompt-injection exposure.
- **Statistics:** comparisons paired by seed; bootstrap confidence intervals; effect sizes; variance across repeats
  shown, not hidden. A report says when a difference is within noise.
- More task families than bowling, so results don't depend on one kind of task (4.5, planned).

**Done when:** an experiment report shows each metric per arm with intervals and the paired difference, and
re-scoring a finished experiment after a metric change produces a new report without re-running anything.

### Phase 5: FAIR records

Status: planned. Nothing in this phase is built. The OTel GenAI traces (5.3) are tracked with the MLflow stream in
[Streams](#streams).

- **Findable:** an index of experiments and runs searchable by agent, model, task family, metric and date.
- **Accessible:** `maef experiment export` writes a self-contained bundle in open formats (manifests, events,
  transcripts, artifacts, metrics, report).
- **Interoperable:** JSON Schema for manifests and specs; traces follow OpenTelemetry's GenAI conventions; the bundle
  is an RO-Crate with W3C PROV provenance.
- **Reusable:** a licence and citation metadata on every bundle, and `maef experiment rerun <bundle>` repeats it on
  another machine.

**Done when:** a bundle exported here and rerun on a clean machine (for example with `scripts/aws-bench/run.sh`)
reproduces the original conclusions within the reported intervals, and the bundle passes RO-Crate validation.

### Phase 6: From experiment to specialist

Status: planned. Nothing in this phase is built.

- `maef agent promote <experiment> <arm>`: turns the winning arm into a released agent revision (a git tag) that
  links to the experiment record that justified it.
- A released agent runs as a self-contained specialist: from the CLI, through the gateway, or packaged as a bundle
  (definition, skills, pinned profiles and images) that runs anywhere MAEF is installed.
- Regression gate: a new revision of a released agent must not do worse than the current one on its experiment's
  metrics before it is promoted.
- Hardening needed once specialists run unattended or for others (R8): token expiry and rate limits, re-checking
  tokens on open event streams, bounded audit rows for rejected requests, https away from localhost.

**Done when:** a promoted agent runs from a clean install, and its release links to the evidence; a worse revision is
refused by the regression gate.

## Streams

Streams cut across the phases. Each one names its phase, its status and what it aims at. Their packages are in
[PLAN_OF_ACTION.md](PLAN_OF_ACTION.md). The dependencies between packages are drawn in its "Order" section.

### Experiment tracking with MLflow

- **Phase:** 5 (with 5.3). **Status:** planned. Nothing is built.
- **Aim:** make MAEF experiments, runs and traces visible in MLflow. T.1 is a design note on how MAEF objects map onto
  MLflow objects. T.2 sends traces over OTLP. T.3 logs experiments to MLflow.
- **Done when** (proposed): the T.1 design is approved by the owner; a fake-model run's trace is visible in a local
  MLflow server; the metric values of a finished experiment in MLflow match `maef experiment report`.

### Factorial attribution, power and splits

- **Phase:** 4 (4.6 to 4.8). **Status:** 4.6 is in progress and not merged; 4.7 and 4.8 are planned.
- **Aim:** cross factors in one experiment and report each factor's share of an effect (4.6). Work out how many runs a
  question needs before starting (4.7). Keep dev, validation and test seeds apart (4.8).
- **Done when** (proposed): a fake-model 2×2 experiment reports an effect and an interval for each factor; the planner's
  run count matches a hand-computed case; a spec with a seed in two splits is refused.

### Automatic optimiser loop

- **Phase:** after phase 6 (O.1). **Status:** planned. It waits on 4.6, 4.8 and 6.3.
- **Aim:** an agent proposes a variant of another agent; MAEF tests it in an experiment; the variant is kept only if
  it wins beyond noise.
- **Done when** (proposed): a proposal that does not win beyond noise is not kept; a kept proposal links to its
  experiment record and has passed the regression gate (6.3).

### Harness arms

- **Phase:** 3.6 (H.1 to H.7). **Status:** H.1 (model proxy) and H.2 (harness seam) are implemented. H.3 to H.7 are
  planned. H.2 has been verified on rootful docker only; the rootless docker and podman paths are implemented but not
  yet run (CHANGELOG [Unreleased]).
- **Aim:** run an agent under another harness in the same sandbox and through the same model proxy, so that the harness
  is a factor like the model. The harnesses are LangChain Deep Agents, AWS Strands Agents, and later Claude Code and
  Codex CLI (H.7).
- **Done when:** each package has its check in [PLAN_OF_ACTION.md](PLAN_OF_ACTION.md). The H.3 and H.4 checks are in
  [HARNESSES.md](HARNESSES.md). H.6, the three-harness comparison, is a paid run and needs the owner's go-ahead. Until
  H.5, a harness other than `maef` refuses `mcp_servers`.

### Plugins as a factor

- **Phase:** 2 (2.9). **Status:** planned. It waits on A.1.
- **Aim:** a plugin version is pinned and can be set per arm, as the model and the skills can.
- **Done when** (proposed): two arms that differ only in plugin version have different manifest digests.

### Agents as code

- **Phase:** a separate stream (A.0 to A.9), outside the phase order. **Status:** planned, pending the owner's approval
  of the A.0 design. Nothing is built.
- **Aim:** agent components (skills, prompts, plugins, MCP servers, profiles) are versioned and digested, locked in a
  `maef.lock`, planned and applied, stored as OCI artifacts through ORAS, and signed. An alias such as `@champion` moves
  only with an experiment record.
- **Done when:** the A.0 design is approved by the owner. After that, each A package is closed by the check in
  [PLAN_OF_ACTION.md](PLAN_OF_ACTION.md) (proposed).

## Research inputs

Two design proposals feed the streams above. Neither is built. Both were written from the code at their commit, and
both list decisions that wait for the owner.

- [HARNESS_SENSITIVITY.md](HARNESS_SENSITIVITY.md) covers a harness sensitivity audit (Nama et al., arXiv:2612.06911).
  Its proposed work, in order, is: equivalence verdicts, a rerun band, a harness perturbation layer, behaviour metrics,
  a tool-heavy lookup family, and replay and fork. Its "Decision needed" section asks the owner to confirm that order
  and to say where the perturbation layer lives. The items touch the report (4.4), the metrics (4.2), a task family
  (4.5) and replay (2.8).
- [HER_BENCH.md](HER_BENCH.md) covers HER-Bench (arXiv:2612.09903). Its proposed items are: a quality-cost view and a
  dev/held-out gap flag (both in the report, 4.4 and 4.8), deterministic gates before graded metrics (4.1, 4.2), a
  clean-room mode for external CLI harnesses (H.3, H.4, H.7), an LLM-judge metric group, cluster-aware aggregation, and
  harness-evolution runs (O.1). The owner has to decide whether MAEF hosts an LLM judge, whether a slice of the
  benchmark is reproduced, and what noise reference the gap flag uses.

## Later

- API capacity and shutdown under many live streams (R9); readiness check, backups, schema version, worker container
  labels (R10). These matter for a shared, always-on service more than for a single-user lab.
- Remote ephemeral workers (backend step 13) for experiments larger than one machine.
- Decision models (backend step 9).

## Open questions

- **Answered:** should arms also be able to swap the harness? Yes. The harness is a factor: `runtime.harness` is
  implemented (H.2), and the three-harness comparison is planned as H.6 (package 3.6).
- Still open: one researcher on one machine, or a shared lab with several people and remote workers? This decides when
  R8–R10 move up.
- Still open: is there a target venue for FAIR records (a paper, a public results archive) whose format we should
  match? The plan (5.1, 5.2) uses open formats and RO-Crate with PROV. The venue decides only any extra fields.
- ty is still a preview release; if it blocks CI on valid code, run it as a warning until it stabilises.
