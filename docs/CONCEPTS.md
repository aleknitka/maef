# MAEF concepts

You changed a prompt, a skill, a model or a setting. Did it help, or was the difference noise? MAEF answers
that question. It does so like an A/B test with replicates: each setup (an *arm*) runs on the same task
instances, each instance runs more than once (*repeats*), and the report gives a difference with an interval
and a verdict. Agent runs are not deterministic, so one run per arm tells you very little.

This page defines the words MAEF uses, in plain terms. Each section links to the deep document. The
[glossary](#glossary) at the end lists every term in one line.

## From spec to verdict

```mermaid
flowchart TD
    S["Experiment spec (YAML)"] --> A["Arms x task instances<br/>(family, noise level, seed)"]
    A --> R["Repeats of each instance"]
    R --> N["Runs"]
    N --> B["Each run: in a sandbox,<br/>within its budget, recorded"]
    B --> M["Metrics per run<br/>(hidden_pass_rate, tokens_total, cost_usd, turns)"]
    M --> REP["Report: per-arm summary,<br/>effect and interval, verdict"]
```

## Agent

An agent is a folder under `agents/` with an `agent.yaml` file and its instruction files. It names the
model profile, the sandbox profile, the tools, the skills and the budget. The folder is in Git, so every
change to an agent can be reviewed. You run an agent with `maef run`.

```yaml
# agents/tdd-engineer/agent.yaml (part)
id: tdd-engineer
instructions: SYSTEM.md
tools: [run_command, read_agent_file]
runtime:
  model_profile: local-default
  sandbox_profile: python-sandbox
```

Deep dive: [MANUAL.md](MANUAL.md#the-ideas-you-need), [COMPONENTS.md](COMPONENTS.md).

## Component and lock

A component is a versioned piece that an agent can be built from: a skill, a prompt, a plugin, an MCP
server, a model profile or a sandbox profile. Each component is a folder with a `component.yaml` file. Its
content has a digest (`sha256:` and a hash of the files), so the digest is the identity and the version
label is not proof of content.

An agent lists its components with a constraint such as `skill/tdd@^1.2.0`. The lock file `maef.lock`
records the exact version and digest that each reference resolved to. You create or update it with
`maef lock`, and you commit it. When an agent has components, runs use only the locked digests. If the lock
is missing or stale, the run is refused with `lock_missing` or `lock_stale`.

```bash
maef lock                  # resolve what is missing or changed
maef lock --check          # exit 1 if the lock is stale (for CI)
```

Deep dive: [COMPONENTS.md](COMPONENTS.md#lock-file).

## Variant (`agent@variant`)

A variant is a named change to an agent. It lets you run two setups of the same agent without two agent
folders. You declare it under `variants:` in `agent.yaml`, and you select it with `agent@variant`.

```yaml
# agents/tdd-engineer/agent.yaml (part)
variants:
  no-python-skill:
    description: Ablation - without the python-sandbox skill.
    skills: {remove: [skills/python-sandbox.md]}
```

```bash
maef run tdd-engineer@no-python-skill "Build the slugify module" --wait
```

A variant can change the instructions, the skills, the runtime (model and sandbox profile) and the budget.
Deep dive: [RUNNING.md](RUNNING.md#variants).

## Model profile

A model profile says which model server MAEF calls and how. It is a YAML file in `model-profiles/`, for
example `local-default.yaml`. Each machine has its own profiles. They are never committed, and they hold no
secrets. An agent names one with `runtime.model_profile`. A profile can also carry a `pricing` block, which
MAEF uses to estimate cost.

Deep dive: [MANUAL.md](MANUAL.md#the-ideas-you-need), [RUNNING.md](RUNNING.md).

## Sandbox profile

A sandbox profile sets how the container that runs an agent's commands is built. The container is locked
down: read-only, no network, and no special permissions. Profiles are YAML files in `sandbox-profiles/`, and
an agent names one with `runtime.sandbox_profile`. Containers run with Podman or Docker.

Deep dive: [MANUAL.md](MANUAL.md#the-ideas-you-need), [SECURITY.md](SECURITY.md).

## Harness

A harness is the loop that drives the model. It sends the prompt, reads the model's tool calls, runs the
tools and sends the results back. MAEF has a built-in harness, `maef`. It can also run other frameworks as
sandboxed containers: `deepagents`, `strands`, `claude-code` and `codex`. Every harness reaches the model
through the same MAEF proxy, so tokens, cost and budget are counted the same way for all of them. You select
one with `runtime.harness`.

```yaml
runtime:
  harness: deepagents        # default: maef
```

Deep dive: [HARNESSES.md](HARNESSES.md).

## Run

A run is one task given to one agent. It has a status, a budget, an event log and result files. You can
inspect it with `maef status <run_id>`, `maef events <run_id>` and `maef result <run_id>`.

Each run keeps a manifest. The manifest records the conditions the run used: the agent digest, the variant,
the components and the budget. A run ends in one of three classes:

- `agent`: the agent's own outcome, for example it ran out of tokens.
- `infrastructure`: the run was lost for a reason that is not the agent's result, for example the worker
  died, the provider failed or the sandbox failed.
- `configuration`: the setup is wrong and the same failure would repeat on every attempt, for example the
  provider refuses the key.

Only the `agent` ending is the agent's result. Infrastructure and configuration endings are shown apart
from the score.

Deep dive: [MANUAL.md](MANUAL.md#everyday-workflows), [BUDGETS_OBSERVABILITY.md](BUDGETS_OBSERVABILITY.md).

## Experiment spec

An experiment is one YAML file, the spec. It lists the arms, the task, the seeds, the repeats and the
metrics. The spec expands into many runs. You check it before you pay for it: `validate` checks the file,
`plan` lists every run, and `estimate` gives the expected cost.

```yaml
schema_version: maef.dev/v1alpha1
id: skill-ablation
question: Does the python-sandbox skill help the TDD engineer?
arms:
  with-skill:
    agent: tdd-engineer
  without-skill:
    agent: tdd-engineer@no-python-skill
fixed: [model_profile, sandbox_profile, tools, budget, instructions]
task:
  family: bowling
  noise_levels: [0, 1, 2]
  seeds: {start: 1, count: 5}
repeats: 3
metrics: [hidden_pass_rate, tokens_total, cost_usd, turns]
budget_per_run: {max_tokens: 300000, max_turns: 30}
ceiling_usd: 2.0
```

```bash
maef experiment validate experiments/examples/skill-ablation.yaml
maef experiment plan experiments/examples/skill-ablation.yaml
maef experiment run experiments/examples/skill-ablation.yaml --yes
```

Deep dive: [MANUAL.md](MANUAL.md#run-an-experiment), [RUNNING.md](RUNNING.md).

## Arm

An arm is one setup in the experiment, such as `with-skill` or `without-skill` above. Each arm names an agent
or a variant. The first arm is the baseline. Every other arm is compared with it. An arm is the thing you
change on purpose, so it is the treatment in the A/B sense.

Deep dive: [STATISTICS.md](STATISTICS.md#in-the-experiment-report).

## Factor and `fixed:`

A factor is a dimension that you vary on purpose in a factorial design. Each factor has two or more levels,
and the arms are the combinations of those levels. A factorial spec uses `design: factorial` and `factors:`
instead of `arms:`. With factors, MAEF can separate the effect of one factor from another, and it can show
an interaction between them.

`fixed:` lists the things that must not change between arms, such as `model_profile` or `budget`. A factor
that you name in `fixed:` cannot also be a factor that the spec changes.

Deep dive: [STATISTICS.md](STATISTICS.md#which-part-drives-the-result-factorial-designs-and-attribution),
[RUNNING.md](RUNNING.md).

## Task family

A task family is a generator of task variants. It has a task text, a set of parameters that can change and a
reference solution. The bowling family is a TDD version of the bowling-score kata. The settings family parses
a small INI-like format. You choose one with `task.family`.

Families exist so that an agent cannot pass by remembering a public answer. The variant that an agent sees
is generated for each seed.

You can also bring your own task: a folder of files under `tasks/` (a prompt template, a grader and a file of cases)
works as a task family, with no code. See [Bring your own task](TASKS.md).

Deep dive: [BENCHMARKS.md](BENCHMARKS.md#task-families-and-noise-levels).

## Instance, seed and noise level

An instance is one task variant: a pair of a seed and a noise level, written `(seed, noise)`. A seed picks
the variant. A noise level says how far the variant moves from the well-known task. Level 0 is the classic
task. Higher levels change more rules, such as pin counts or bonus rules for bowling.

```yaml
task:
  family: bowling
  noise_levels: [0, 1, 2]
  seeds: {start: 1, count: 5}     # 5 seeds x 3 noise levels = 15 instances
```

Both arms get the same instances. This is why the comparison is paired: the two arms are never compared on
different tasks. The hidden acceptance tests for an instance are generated from the reference for that exact
variant.

Deep dive: [BENCHMARKS.md](BENCHMARKS.md#task-families-and-noise-levels),
[STATISTICS.md](STATISTICS.md#why-paired).

## Repeat

A repeat is one more run of the same arm on the same instance. Agent runs vary from one run to the next, so
repeats measure the run-to-run noise. The spec sets the number with `repeats:`. MAEF averages the repeats of
an instance first, and then compares the averages.

The number of runs in a spec is arms x seeds x noise levels x repeats. The skill-ablation spec above has
2 x 5 x 3 x 3 = 90 runs.

Deep dive: [STATISTICS.md](STATISTICS.md#why-paired).

## Split (dev, validation, test)

Every seed of a task family belongs to one split. `dev` is for tuning: about 60% of seeds. `validation` is
for choosing between candidates: about 20%. `test` is for the final claim: about 20%. The split of a seed is
fixed by a hash, so it is the same in every experiment.

Tuning on a seed and then reporting on the same seed gives an optimistic result, so the headline comparison
uses `validation` and `test` only. You choose the split with `split:` in the spec.

```yaml
split: validation
```

Each use of the test split is recorded, because every use spends some of the test seeds as evidence. If a
spec uses test seeds without declaring a split, the run is recorded as unacknowledged, and its numbers are
not a final claim. To use test seeds on purpose, you pass `--use-test-split --reason "..."`, and the reason
is recorded.

Deep dive: [STATISTICS.md](STATISTICS.md#held-out-splits-why-the-headline-never-uses-dev),
[RUNNING.md](RUNNING.md#held-out-splits-dev-validation-and-test).

## Metrics

A metric is a number that MAEF stores for each run. Each metric has a direction: higher is better, lower is
better, or none. You choose metrics in the spec with `metrics:`. The main ones are:

- `hidden_pass_rate`: the share of hidden test cases that the agent's code passed. Higher is better. A run
  lost to an infrastructure failure has no value for this metric.
- `tokens_total`: input plus output tokens. Lower is better.
- `cost_usd`: the cost in US dollars, as the provider reports it, or priced from the model profile. Lower is
  better.
- `turns`: the number of model turns in the run. Lower is better.

`maef metrics list` shows every metric with its group, unit and direction.

Deep dive: [BENCHMARKS.md](BENCHMARKS.md#metric-reference).

## Effect, interval and verdict

The effect is the mean of the per-instance differences: for each instance, the other arm's score minus the
baseline's score, then the mean over instances. The interval is a 95% percentile bootstrap. It resamples
instances, not repeats. The verdict combines the interval and a permutation p-value. With several
comparisons, the p-values are corrected with Holm.

The verdicts are:

- `better` or `worse`: the interval excludes zero, the corrected p-value is at most 0.05, and the metric has
  a known direction. `higher` or `lower` replaces them when the metric has no direction.
- `within_noise`: the data do not separate the arms. It does not show the arms are equal.
- `insufficient_data`: there are fewer than 2 complete pairs of instances.

A report line looks like this:

```text
B vs A on m: +2.00 (95% CI +1.00 to +3.00), better (n=6 instances)
```

The effect size `d_z` is the mean difference divided by the standard deviation of the per-instance
differences. It describes how consistent the difference is. The verdict does not use it.

Deep dive: [STATISTICS.md](STATISTICS.md#verdicts-and-wording),
[STATISTICS.md](STATISTICS.md#mean-difference-and-its-interval).

## Budget and ceiling

A budget limits one run: `max_tokens`, `max_turns` and `max_duration_seconds`. Before a run starts, MAEF
reserves its worst case from the account. A call that does not fit the budget is refused with HTTP 429
`budget_exhausted`. The run ends cleanly, and the unused tokens are returned.

A ceiling limits a whole experiment. `ceiling_usd` stops the experiment before it would pass that many US
dollars. `maef experiment estimate` shows the expected cost before you run it.

```yaml
budget_per_run: {max_tokens: 300000, max_turns: 30}
ceiling_usd: 2.0
```

Deep dive: [BUDGETS_OBSERVABILITY.md](BUDGETS_OBSERVABILITY.md), [MANUAL.md](MANUAL.md#watch-the-budget).

## If you know A/B testing

| A/B testing | In MAEF | Note |
|---|---|---|
| Arm, treatment or control | Arm, one setup in the spec. The first arm is the baseline. | Same idea. The baseline is the first arm, not a fixed "control". |
| Replicate | Repeat, one more run of an arm on an instance. | Needed because model output varies on the same task. |
| Unit, blocking factor | Instance, a `(seed, noise)` pair. | Each instance is a block. Both arms run on every block, so the comparison is paired. |
| Decision, with multiple-comparison correction | Verdict, after Holm correction across the comparisons of one report. | MAEF corrects only within one report. Separate experiments are not corrected together. |

Where MAEF differs: the model is noisy, so one run per instance is not enough. You need repeats of the same
instance. The interval resamples instances, not repeats, because repeats of one instance are not
independent. The sample size is in instances, and with few instances the smallest achievable p-value is
large. A directional verdict needs at least 6 instances.

Deep dive: [STATISTICS.md](STATISTICS.md#how-many-instances-do-i-need).

## Glossary

| Term | Definition | Link |
|---|---|---|
| Agent | A folder in `agents/` with `agent.yaml` and instruction files, kept in Git. | [MANUAL.md](MANUAL.md#the-ideas-you-need) |
| agent@variant | Runs a named variant of an agent, for example `tdd-engineer@no-python-skill`. | [RUNNING.md](RUNNING.md#variants) |
| Append-only log | The event record for runs. Events cannot be changed or deleted through the application. | [ARCHITECTURE.md](ARCHITECTURE.md) |
| API | The service that checks requests, reserves budgets, keeps the log and hands out work. It never runs agent code. | [MANUAL.md](MANUAL.md#the-ideas-you-need) |
| API token | A bearer token for the API. It has scopes, such as `read` or `runs:write`, and it can expire. | [RUNNING.md](RUNNING.md) |
| Arm | One setup in an experiment. The first arm is the baseline. | [STATISTICS.md](STATISTICS.md#in-the-experiment-report) |
| Artifact | A result file of a run. It is stored under its sha256 fingerprint and checked when read. | [MANUAL.md](MANUAL.md#the-ideas-you-need) |
| Attribute | `maef experiment attribute`: splits the effect of a factorial experiment between its factors. | [STATISTICS.md](STATISTICS.md#which-part-drives-the-result-factorial-designs-and-attribution) |
| Bootstrap interval | A range from resampling the instances many times. The default is 95%. | [STATISTICS.md](STATISTICS.md#mean-difference-and-its-interval) |
| Budget | Token, turn and duration limits for one run. Reserved before the run starts. | [BUDGETS_OBSERVABILITY.md](BUDGETS_OBSERVABILITY.md) |
| Ceiling (`ceiling_usd`) | The cost limit for a whole experiment, in US dollars. | [RUNNING.md](RUNNING.md) |
| Component | A versioned, content-addressed part of an agent: skill, prompt, plugin, MCP server, or profile. | [COMPONENTS.md](COMPONENTS.md) |
| Container sandbox | The locked-down container where an agent's commands run. | [SECURITY.md](SECURITY.md) |
| d_z | The paired effect size: mean difference divided by the standard deviation of the per-instance differences. | [STATISTICS.md](STATISTICS.md#effect-size-d_z) |
| Decision model | A model that answers typed questions about a state instead of writing text. Run with `maef decide`. | [DECISION_MODELS.md](DECISION_MODELS.md) |
| Definition digest | The hash of an agent's files, recorded in the run. It is the bare hex form, not the `sha256:` component identity. | [COMPONENTS.md](COMPONENTS.md#digests) |
| Digest | The `sha256:` hash that identifies a component, an image or a file by its content. | [COMPONENTS.md](COMPONENTS.md#digests) |
| Dev, validation, test | The three seed splits. Tune on dev, choose on validation, report on test. | [STATISTICS.md](STATISTICS.md#held-out-splits-why-the-headline-never-uses-dev) |
| Draft | `maef draft`: changes an agent on its own Git branch until a person merges it. | [MANUAL.md](MANUAL.md#write-your-own-agent) |
| Effect | The mean of the per-instance differences between an arm and the baseline. | [STATISTICS.md](STATISTICS.md#mean-difference-and-its-interval) |
| Egress | Network traffic that leaves a container. An allowlist proxy decides which destinations are allowed. | [SECURITY.md](SECURITY.md) |
| Event log | The list of events of one run, shown by `maef events`. | [MANUAL.md](MANUAL.md#everyday-workflows) |
| Factor | A dimension varied on purpose in a factorial design. | [RUNNING.md](RUNNING.md) |
| `fixed:` | The spec list of things that must not change between arms. | [RUNNING.md](RUNNING.md) |
| Harness | The loop that drives the model and runs its tools. `maef` is built in. | [HARNESSES.md](HARNESSES.md) |
| hidden test, hidden_pass_rate | Test cases that the agent does not see. `hidden_pass_rate` is the share it passes. | [BENCHMARKS.md](BENCHMARKS.md#what-is-measured) |
| Holm correction | The correction for several comparisons. It keeps the chance of any false positive at 5%. | [STATISTICS.md](STATISTICS.md#multiple-comparisons) |
| Infrastructure ending | A run lost for a reason that is not the agent's result. | [BUDGETS_OBSERVABILITY.md](BUDGETS_OBSERVABILITY.md) |
| Configuration ending | A run that failed because the setup is wrong. The same failure repeats on every attempt. | [RUNNING.md](RUNNING.md) |
| Instance | A `(seed, noise)` pair: one task variant. It is the unit of the paired comparison. | [STATISTICS.md](STATISTICS.md#why-paired) |
| Lock (`maef.lock`) | The file with the exact versions and digests of an agent's components. | [COMPONENTS.md](COMPONENTS.md#lock-file) |
| Ledger | The store for runs, events, token reservations, keys and the audit log. | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Manifest (run) | The record of the conditions a run used: agent digest, variant, components, budget. | [COMPONENTS.md](COMPONENTS.md#the-run-manifest) |
| MCP server | A packaged tool, for example a web fetch, that runs in its own container behind a filtering proxy. | [MANUAL.md](MANUAL.md#the-ideas-you-need) |
| Model profile | The model server that an agent calls, in `model-profiles/*.yaml`. Never committed. | [RUNNING.md](RUNNING.md) |
| Noise level | How far a task variant moves from the well-known task. Level 0 is the classic task. | [BENCHMARKS.md](BENCHMARKS.md#task-families-and-noise-levels) |
| OCI runtime | The low-level program that starts a container. Podman and Docker use one underneath. | [SECURITY.md](SECURITY.md) |
| OpenTelemetry, Prometheus | Standards for traces and metrics that MAEF can export. | [BUDGETS_OBSERVABILITY.md](BUDGETS_OBSERVABILITY.md) |
| p_adj | The p-value after Holm correction across the comparisons of one report. | [STATISTICS.md](STATISTICS.md#multiple-comparisons) |
| Paired comparison | A comparison where each instance gives one difference, so the arms are matched by instance. | [STATISTICS.md](STATISTICS.md#why-paired) |
| Permutation p-value | The p-value from all sign patterns of the per-instance differences. | [STATISTICS.md](STATISTICS.md#permutation-p-value) |
| Pinned | Fixed to an exact version, revision or digest, so that it cannot move. | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Podman | A container tool. MAEF uses it, or Docker, for sandboxes. | [MANUAL.md](MANUAL.md#what-you-need) |
| Power | The chance of finding an effect of a given size. `maef experiment power` estimates it from a pilot. | [STATISTICS.md](STATISTICS.md#power-and-sample-size-how-many-seeds-and-repeats) |
| Profile | Short for model profile or sandbox profile. | [RUNNING.md](RUNNING.md) |
| Repeat | One more run of the same arm on the same instance. | [STATISTICS.md](STATISTICS.md#why-paired) |
| Rootless | A container that runs without root rights on the host. Rootless Podman is required by default. | [SECURITY.md](SECURITY.md) |
| Run | One task given to one agent, with a status, a budget, an event log and result files. | [MANUAL.md](MANUAL.md#everyday-workflows) |
| Sandbox profile | The settings of a sandbox container, in `sandbox-profiles/*.yaml`. | [MANUAL.md](MANUAL.md#the-ideas-you-need) |
| Seed | The number that picks a task variant within a family. | [BENCHMARKS.md](BENCHMARKS.md#task-families-and-noise-levels) |
| Skill | A folder with `SKILL.md` and optional scripts and references, loaded into an agent. | [COMPONENTS.md](COMPONENTS.md#format) |
| SSE | Server-sent events: the live event stream of a run. | [BUDGETS_OBSERVABILITY.md](BUDGETS_OBSERVABILITY.md) |
| Split | The dev, validation or test role of a seed. | [STATISTICS.md](STATISTICS.md#held-out-splits-why-the-headline-never-uses-dev) |
| Task family | A generator of task variants, for example `bowling`. | [BENCHMARKS.md](BENCHMARKS.md#task-families-and-noise-levels) |
| TDD | Test-driven development: write a failing test, make it pass, then refactor. The TDD trace checks the order. | [BENCHMARKS.md](BENCHMARKS.md#what-is-measured) |
| Tool calling | A model feature: the model asks for a named tool with arguments, and the worker runs it. Agents with tools need such a model. | [RUNNING.md](RUNNING.md) |
| Verdict | The result of a comparison: `better`, `worse`, `higher`, `lower`, `within_noise` or `insufficient_data`. | [STATISTICS.md](STATISTICS.md#verdicts-and-wording) |
| `@2` suffix | The version of a metric's definition in the metric registry, as in `success@2`. A report shows it so two reports are only compared when they measured the same thing. | [STATISTICS.md](STATISTICS.md) |
| WSL2 | Windows Subsystem for Linux, version 2. The README lists it as a platform for container sandboxes. | [README](https://github.com/aleknitka/maef#readme) |
| Worker | The process that runs agents: it asks the API for work, calls the model, runs tools and reports back. | [MANUAL.md](MANUAL.md#the-ideas-you-need) |
| Worker credential | The secret that a worker uses to authenticate to the API. It is bound to its lease. | [MANUAL.md](MANUAL.md#first-run-in-five-steps) |
| `MAEF_EXECUTION_ENABLED` | Set to 1 on the API to allow runs to start. Without it the API answers 501. | [MANUAL.md](MANUAL.md#first-run-in-five-steps) |
| `MAEF_ALLOW_DIRTY` (dirty) | Set to 1 to allow a checkout with uncommitted changes. Such a run is marked `dirty`. | [RUNNING.md](RUNNING.md) |
