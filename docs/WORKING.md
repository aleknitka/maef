# Giving agents work

How to run agents and experiments from the CLI: submitting runs, writing experiment specs, variants and
per-agent settings, held-out splits, factorial designs, reading reports, metrics and exports. Setup is in
[RUNNING.md](RUNNING.md); the concepts are in [CONCEPTS.md](CONCEPTS.md).

**Command line** (`maef`; exit codes: 0 ok, 1 failure (run failed or cancelled, API error such as an unknown agent or variant), 2 usage error, 3 timeout):

```bash
maef agents
maef preview research-analyst "Summarise RFC 9110 caching"          # shows the budget, runs nothing
maef run research-analyst "Summarise RFC 9110 caching" --max-tokens 50000 --wait --timeout 300
echo "long instruction" | maef run research-analyst - --json
maef status <run-id>
maef events <run-id> --follow
maef cancel <run-id>
maef result <run-id>                         # the output.md text
maef artifacts <run-id>
maef get sha256:<digest> -o out.bin          # downloads and checks the fingerprint
```

**Terminal UI:** `cd apps/tui && bun install` once, then `make tui`. Keys: `1`/`2`/`3`/`4` agents, new run, runs,
experiments; `Enter` select; in a new run `Tab` next field, `ctrl+p` preview, `ctrl+s` submit; in a run `c` cancel,
`r` result, `a` artifacts; in an experiment `s` stop (it asks first); `Esc` back; `q` quit. Works over SSH and in
WSL2, macOS and Linux terminals.

**HTTP:** the API is documented at http://127.0.0.1:8765/docs. Live events are server-sent events:

```bash
curl -N -H "Authorization: Bearer $MAEF_API_TOKEN" http://127.0.0.1:8765/api/v1/runs/$RUN_ID/events
curl -X POST -H "Authorization: Bearer $MAEF_API_TOKEN" http://127.0.0.1:8765/api/v1/runs/$RUN_ID/cancel
```

Reconnect with the header `Last-Event-ID: <last seq>` to continue where you left off. A queued run cancels at once;
a running one stops within one heartbeat (about 15 s) and is charged only for what it used.

**Web Studio** (`cd apps/studio && npm install && npm run dev`, http://127.0.0.1:5173) shows agents and profiles, but
it cannot send tokens yet, so with login on it only works with `MAEF_AUTH_DISABLED=1`.

## Variants

A variant is a named change to an agent, for comparing two setups. Declare it under `variants:` in the agent's
`agent.yaml`:

```yaml
variants:
  no-python-skill:
    description: Ablation - without the python-sandbox skill.
    skills: {remove: [skills/python-sandbox.md]}
  short-run:
    description: A shorter prompt and fewer turns.
    instructions: SYSTEM-SHORT.md
    budget: {max_turns: 20}
```

Run it with `agent@variant`:

```bash
maef preview tdd-engineer@no-python-skill "Build the slugify module"
maef run tdd-engineer@no-python-skill "Build the slugify module" --wait
```

A variant can change `instructions`, `skills`, `runtime` (the model and sandbox profiles) and `budget`. It can
narrow `tools`, `mcp_servers` and `budget`, but it cannot add tools, MCP servers, network access or budget above
the base agent. The base agent sets the limit. Lists take a plain list to replace them, or `{add: [...], remove: [...]}`
to edit them. The full rules are in [packages/contracts/CONTRACTS.md](contracts.md).

`maef lint` applies each variant and checks it. Its problems are printed with a `variants.<name>: ` prefix, for
example `variants.short-run: unknown tool: <name>`. Run `maef lint` before you run a variant.

An unknown variant is refused and nothing runs. The API returns HTTP 404 with `code: unknown_variant` and the list of
variants the agent has:

```json
{"detail": {"code": "unknown_variant", "message": "agent tdd-engineer has no variant 'nope'; known: no-python-skill, short-run", "known": ["no-python-skill", "short-run"]}}
```

A malformed reference, or a variant that widens the base agent, returns HTTP 409 with `code` and `message`. Each run
records its variant in `variant`, and the agent id stays the base id.

A run can also carry an inline overlay: the fields of a variant, applied after the named variant, if any. Over HTTP it
is the `overrides` field of the run body. The Python client takes it as `overrides=`:

```python
client.submit("tdd-engineer", "Build the slugify module", overrides={"budget": {"max_turns": 10}})
```

An overlay follows the same envelope rule as a variant. One that widens the agent returns 409 `variant_widens`, and an
unknown field returns 422. Its canonical bytes are part of the run's pinned definition and digest, and the worker checks
them before the run starts. The overlay travels inside the run's pinned definition, so it needs no schema change.

## Model settings per agent (`runtime.model`)

An agent can set the request settings of its model calls under `runtime.model`. The model profile still chooses the
endpoint:

```yaml
runtime:
  model_profile: local-default
  model:
    temperature: 0.2
    top_p: 0.9
    max_output_tokens: 1024    # may lower the profile's cap, never raise it
    seed: 7
    optional: [seed]           # Anthropic and Bedrock cannot send seed: it is ignored there, not refused
```

A variant changes only the fields it sets. This one keeps `top_p` and `max_output_tokens` and sets `temperature` to 0:

```yaml
variants:
  cold:
    description: Same agent, temperature 0.
    runtime:
      model:
        temperature: 0
```

Run it with `maef run tdd-engineer@cold "Build the slugify module" --wait`.

- `maef lint` refuses a setting the profile's adapter cannot send, unless it is listed in `optional`, and checks each
  variant. The wire name of each setting on each adapter is in the table in
  [packages/contracts/CONTRACTS.md](contracts.md) ("runtime.model").
- `optional` lets a run ignore a setting the adapter cannot send, or drop one the provider rejects. A dropped setting
  is not sent again in that run, and its turn is resent without it.
- A provider rejection of a setting that is not optional ends the run as `setting_rejected`. It is a configuration
  ending, so it is not scored, and the experiment scheduler does not retry it (see
  [When an experiment stops on a configuration failure](#when-an-experiment-stops-on-a-configuration-failure)).
- The run's `run.settings` event gives each setting's final status (`sent`, `ignored` or `rejected`).

## Skills inline or on demand (`runtime.skills_mode`, experimental)

`skills_mode` decides how the agent's skills reach the model. `on_demand` (the default) lists them and the agent reads
them with `read_agent_file`. `inline` also renders each skill file into the system prompt, sorted by path. Two variants
of one agent compare the two as a factor:

```yaml
variants:
  inline:
    description: Same agent, skills rendered into the system prompt.
    runtime:
      skills_mode: inline
  on-demand:
    description: Same agent, skills read with read_agent_file.
    runtime:
      skills_mode: on_demand
```

Keep `tool_limits` the same in both arms, so the comparison changes only the skills. Run one arm with
`maef run tdd-engineer@inline "Build the slugify module" --wait`. Each run's manifest records `harness.skills_mode`, and
the two arms differ in `agent.variant`, `prompt` and `harness.skills_mode`.

- Every inline skill file and the instructions must be UTF-8 text. `maef lint` reports a file that is not.
- Skill text is inserted unescaped, so a skill that contains `</skill>` ends its block early.
- To test the two as arms of an experiment, put `agent@inline` and `agent@on-demand` in the spec's `arms`.

## See what an arm sends: `maef agent render`

```
maef agent render AGENT[@VARIANT] [--task TEXT] [--profile ID] [--overrides FILE.yaml] [--format text|json] [--diff OTHER_REF]
```

`--task` sets the task instruction (default: the placeholder `<task instruction>`). `--profile` renders with another
model profile in place of the agent's. `--overrides` applies an inline overlay, the fields of a variant in a YAML file,
after the variant. `--format json` prints exactly the request body. `--diff` prints a unified diff
of this render against `OTHER_REF`'s, or `(no differences)`.

To see what an overlay changes, save this as `inline.yaml`:

```yaml
runtime:
  skills_mode: inline
```

Then render the agent with it:

```
$ maef agent render tdd-engineer --overrides inline.yaml --format json
```

A file that is not a valid overlay exits 1 with an error that names `--overrides`.

Use it to check that two arms differ only in the factor under test before paying for a run:

```
$ maef agent render tdd-engineer@low --diff tdd-engineer@medium --format json
--- tdd-engineer@low
+++ tdd-engineer@medium
@@ -11,7 +11,7 @@
     }
   ],
   "model": "openai/gpt-oss-20b",
-  "reasoning_effort": "low",
+  "reasoning_effort": "medium",
   "tools": [
```

The text output has these sections: `== system prompt ==`, `== first user message ==`, `== tool definitions ==`,
`== model settings ==` (each setting with `sent`, `unset` or `ignored`, and its wire name, for example
`reasoning_effort: sent value="low" wire=reasoning_effort`), `== tool limits ==`, `== model profile ==` and
`== digests ==`.

The `== digests ==` section shows the definition digest and the would-be manifest digest. Its `assumes:` line lists
what the manifest digest covers: this task text, the agent's own budget, the built-in tool specs, no sandbox container
info, and this host's environment and harness version. Its `run time only:` line lists what the digest does not
cover, and what makes a real run's digest differ: run ID and time, a `--max-*` budget override, the sandbox runtime's
info, MCP tool lists, and a different host or harness build.

What render does not do:

- It makes no model call, reads no credential and starts no MCP server.
- If the agent has MCP servers, the render prints a note that their tools are not in the request, and the manifest
  digest reads `not computed (MCP tools unknown)`. With `--format json` the note goes to stderr.

`--format json` is the first request body that a run sends. A test checks that it matches the body the fake model
receives, compared as canonical JSON.

## Ask a question: `maef experiment new`

`maef experiment new` writes an experiment spec from a question, so you do not write the YAML by hand. The question
picks the one factor that differs between arms:

```bash
maef experiment new --agent hello --question skill --skill NAME --task capitals --size smoke
```

| question | flags | arms compare |
| --- | --- | --- |
| `prompt` | `--a FILE --b FILE` | two instructions files. Both must be inside the agent's folder. |
| `model` | `--a PROFILE --b PROFILE` | two model profiles |
| `skill` | `--skill NAME` | the agent with the skill against the agent without it |
| `setting` | `--setting KEY --values V1,V2` | two or more values of one model setting, for example `--setting temperature --values 0,0.7` |
| `harness` | `--a HARNESS --b HARNESS` | two harnesses |

Every question also needs `--agent`, `--task` and `--size`. Leave out the flags in a terminal and the command asks
for each one.

`--size` sets the seeds and repeats per arm:

| size | seeds x repeats | smallest difference detected with 80% power |
| --- | --- | --- |
| `smoke` | 5 x 1 | about 0.53 |
| `standard` | 20 x 2 | about 0.19 |
| `thorough` | 40 x 3 | about 0.11 |

These figures assume a spread (SD) of 0.3 on a 0 to 1 pass rate, because no pilot exists yet. Run a pilot, then
`maef experiment power` for a measured value. `smoke` checks that the experiment runs. It does not give a verdict.

The command writes the arms as `overrides:` in `experiments/<name>.yaml`. It never changes `agent.yaml`. The
`fixed:` line lists every other factor, so the spec is refused if an arm changes one of them. The spec uses
`split: dev`. Pass `--force` to overwrite an existing `experiments/<name>.yaml`.

Before the command runs anything, it shows the run count, a cost estimate and the lint result, and asks to proceed.
`--yes` runs the experiment without asking. `--no-run` writes the spec and stops.

## Experiment specs

An experiment spec is a YAML file that says what two or more arms are compared on. The example is
`experiments/examples/skill-ablation.yaml`. Its arms use the `local-default` model profile that `maef init`
creates, so in a fresh checkout `validate` reports that profile as missing - that is expected. Check it, then
list the runs it expands to. Nothing is run:

```bash
maef experiment validate experiments/examples/skill-ablation.yaml
maef experiment plan experiments/examples/skill-ablation.yaml
maef experiment plan experiments/examples/skill-ablation.yaml --json
```

`validate` prints one line when the spec is valid:

```
ok: skill-ablation (2 arms, 90 runs)
```

`plan` prints the arms, the factors that differ between them and the runs, then one row per run:

```
experiment: skill-ablation
question: Does the python-sandbox skill help the TDD engineer?
arms:
  with-skill: tdd-engineer
  without-skill: tdd-engineer@no-python-skill
factors under test: skills
runs: 90
arm seed noise repeat split
with-skill 1 0 1 -
without-skill 1 0 1 -
```

Each arm is pinned to a model profile, so the profile must exist. Run `maef init` once to create
`model-profiles/local-default.yaml`. Without it, both commands fail with `Model profile not found: local-default`
and exit 2. `maef lint` shows the same problem as a warning, and it still exits 0.

Errors go to stderr, one per line as `path: message`, and the exit code is 2. The rules, the `--json` shape and
the exit codes are in [packages/contracts/CONTRACTS.md](contracts.md).

`maef experiment estimate` prices a spec before anything runs. It uses each arm's model profile and, when the project
has a ledger, the token use of earlier runs of the same agent and profile. It submits nothing:

```bash
maef experiment estimate experiments/examples/skill-ablation.yaml
maef experiment estimate experiments/examples/skill-ablation.yaml --json
```

A cost needs a `pricing` block on the model profile, in US dollars per million tokens. Copy the numbers from the
provider's page and fill in `source` and `as_of`. Without the block, the arm's cost is `unknown`, and so is the total.
A profile on `none:local` is free, and so is a remote profile with every price at 0 (labelled "priced at $0").
An arm with inline `overrides` is priced from the profile its overlay resolves to. `examples/model-profiles/openrouter-inkling.yaml`
has a commented example. A spec's `ceiling_usd` stops the experiment before it would pass that many dollars.

## Held-out splits: dev, validation and test

Every seed belongs to one split: `dev` (tune on it), `validation` (choose between candidates) or `test` (report final
claims). The split of a seed comes from a hash of the task family and the seed, so it is the same in every
experiment. For the bowling family, seeds 4, 11 and 16 are `validation`, and seeds 1, 2 and 3 are `test`. See
"Held-out seed splits" in [packages/contracts/CONTRACTS.md](contracts.md), and
[docs/STATISTICS.md](STATISTICS.md#held-out-splits-why-the-headline-never-uses-dev) for why.

Set `split` to run one split. With `{start, count}` seeds, `count` seeds of that split are taken, scanning upward from
`start`. Save this as `skill-ablation-validation.yaml`:

```yaml
schema_version: maef.dev/v1alpha1
id: skill-ablation-validation
question: Does the python-sandbox skill help the TDD engineer on validation seeds?
arms:
  with-skill:
    agent: tdd-engineer
  without-skill:
    agent: tdd-engineer@no-python-skill
fixed: [model_profile, sandbox_profile, tools, budget, instructions]
task:
  family: bowling
  noise_levels: [0, 1, 2]
  seeds: {start: 1, count: 3}
split: validation
repeats: 3
metrics: [hidden_pass_rate, tokens_total, cost_usd, turns]
budget_per_run: {max_tokens: 300000, max_turns: 30}
```

`plan` shows the split counts. Three seeds times three noise levels, three repeats and two arms is 54 runs:

```text
experiment: skill-ablation-validation
...
runs: 54
splits (runs): validation 54 runs/3 seeds
arm seed noise repeat split
with-skill 4 0 1 validation
without-skill 4 0 1 validation
...
```

`validate` and `plan --json` (`split_counts`) give the same counts.

**Test split.** A plan that includes a `test` seed does not run until you acknowledge it. Save the same spec with
`split: test` (and a new `id`), then give the reason:

```bash
maef experiment run skill-ablation-test.yaml --use-test-split --reason "final claim: python skill, held-out seeds"
```

Without both flags the command prints an error and exits 2, and nothing is created. The use is recorded with its reason
and audited. `maef experiment status <id>` shows `test split used K times (J unacknowledged)` for the same agents and
task family. Resuming a run with `--resume` is not a new use.

**Legacy specs.** A spec with neither `split` nor `splits` runs every seed, as before. If its seeds include `test`
seeds, the plan and the run print a warning, and the use is recorded as unacknowledged. For example, the
`skill-ablation.yaml` example (seeds 1 to 5) prints:

```text
3 of 5 seeds are in the held-out test split; this use is recorded. Set `split:` to avoid it
```

To avoid the warning, set `split:` to the split you mean to run, such as `validation`. A spec that sets `split` and
plans test seeds then needs `--use-test-split --reason` instead.

## Factorial designs and attribution

A factorial spec sets `design: factorial` and names a base agent and factors instead of arms. Each factor has two or
more levels, and each level is an inline overlay with the same fields as a variant. The arms are generated, one per
combination of levels, so you do not write `arms`. An arm name joins the factor and level names with `--`, for
example `skill-with-skill--tool-without-tool`. Save this as `tdd-factors.yaml`:

```yaml
schema_version: maef.dev/v1alpha1
id: tdd-factors
question: Which part of the TDD engineer drives the hidden pass rate, the python skill or the file-reading tool?
base: tdd-engineer
factors:
  skill:
    with-skill:
      description: The python-sandbox skill is loaded.
    without-skill:
      description: The python-sandbox skill is removed.
      skills: {remove: [skills/python-sandbox.md]}
  tool:
    with-tool:
      description: The agent can read its own files.
    without-tool:
      description: The read_agent_file tool is removed.
      tools: {remove: [read_agent_file]}
design: factorial
task:
  family: bowling
  noise_levels: [0, 1, 2]
  seeds: {start: 1, count: 5}
repeats: 3
metrics: [success, hidden_pass_rate]
budget_per_run: {max_tokens: 300000, max_turns: 30}
```

Check it and list its runs. Nothing is run. The base profile `local-default` must exist, as for the other specs:

```bash
maef experiment validate tdd-factors.yaml
maef experiment plan tdd-factors.yaml
```

`plan` shows the generated arms, the factors and the run count, here 4 arms times 3 noise levels, 5 seeds and 3
repeats, which is 180 runs:

```text
experiment: tdd-factors
question: Which part of the TDD engineer drives the hidden pass rate, the python skill or the file-reading tool?
arms:
  skill-with-skill--tool-with-tool: tdd-engineer
  skill-with-skill--tool-without-tool: tdd-engineer
  skill-without-skill--tool-with-tool: tdd-engineer
  skill-without-skill--tool-without-tool: tdd-engineer
factors under test: skills, tools
design: factorial
  factor skill: with-skill, without-skill
  factor tool: with-tool, without-tool
full factorial: every combination of levels
runs: 180
arm seed noise repeat split
```

The rules, in short:

- Two factors must not change the same field. A list edit such as `skills` or `tools` counts as one field. A factor
  and `base_overrides` (an overlay shared by every arm) are checked the same way.
- `fixed` still applies. A factor you name there must not be one that the factors change.
- A fraction, `fraction: 1/2` (or `1/4` and so on), runs part of the full design. Every factor needs exactly two
  levels, and up to seven factors are supported. The plan prints the generators, the defining relation, the
  resolution and which effects are aliased with each other. See
  [docs/STATISTICS.md](STATISTICS.md#which-part-drives-the-result-factorial-designs-and-attribution) for what
  aliasing means.

After a factorial experiment has finished, `attribute` says which factor, or pair of factors, moved a metric:

```bash
maef experiment attribute <id> --metric success --format text
```

The metric must be one of the spec's `metrics`. The command fits the model on your machine from the table the
server returns, so the server does not need statsmodels. It needs the `stats` extra: `uv sync --extra stats` in a
checkout, or `uv pip install 'maef-control-plane[stats]'` for an installed copy. Without it the command prints the
install hint and exits 1. `--format json` prints the whole report. The text report has this shape (the values are
elided here):

```text
experiment: <id>
metric: success (binary; log-odds (population averaged))
model: logistic GEE, exchangeable correlation clustered by instance
intervals: 95% Wald interval from the bias-reduced (Mancl-DeRouen) sandwich covariance
observations: ... runs over ... instances

effects (effect coded; the first level of each factor is the -1 level):
  ...
variance shares (0/1 outcome (linear mixed model on cell means)): factors ..., instance ..., residual ...
cells:
  ...
```

Factorial experiments run end to end. `maef experiment run` accepts a factorial spec, and each generated arm's runs carry
their overlay, so `attribute` reads the finished experiment's runs.

## Run an experiment

`maef experiment run` creates the experiment from the spec and drives it to the end, from this machine, through the
API. The token needs `read` (for reads), `runs:write` (to submit the runs) and `experiments:write` (to create the
experiment and record its status and scores):

```bash
export MAEF_API_TOKEN=$(maef admin token create --name exp --scopes read,runs:write,experiments:write)
maef experiment estimate experiments/examples/skill-ablation.yaml          # what it is likely to cost
maef experiment run experiments/examples/skill-ablation.yaml               # asks to proceed; --yes skips that
maef experiment status <id>      # progress by arm, spend, ceiling and ETA
maef experiment report <id>      # the statistical report as Markdown (the default)
maef experiment report <id> --format json   # the same report as JSON
maef experiment list            # stored experiments, newest first
```

`run` prints `experiment: <id>` first. Keep that id for `status`, `report` and `--resume`.

`report` compares each arm with the first arm of the spec, on the instances the arms share. It prints paired
differences with 95% intervals, effect sizes, corrected verdicts, the losses and the cost. The first lines of a report
look like this (from the fake-data fixture in [example-report.md](experiments/example-report.md), so the numbers mean
nothing):

```markdown
## Comparisons against the baseline

| metric | comparison | diff [95% CI] | d_z | p_adj | verdict |
| --- | --- | --- | --- | --- | --- |
| success@2 | b vs a | +0.688 [+0.562, +0.875] | 2.66 | 0.0234 | better |
| turns@1 | b vs a | 0 [0, 0] | 0 | 1 | within_noise |
| style | b vs a | +0.75 [+0.675, +0.825] | 6.27 | 0.0234 | higher |

- b vs a on success: +0.69 (95% CI +0.56 to +0.88), better (n=8 instances)
```

The statistics behind the verdicts are in [STATISTICS.md](STATISTICS.md). The report sections are described in
"Experiment report" in [CONTRACTS.md](contracts.md).

Stopping and resuming:

- **`maef experiment stop <id> [--reason TEXT]`** stops the experiment from any shell, with a token that has
  `experiments:write`. It prints `<id>: stopped (<reason>)`; the reason defaults to `stopped_by_user`. A running
  `run` submits nothing more, runs already submitted keep going, and the experiment can be resumed. The raw route is
  `POST /api/v1/experiments/<id>/stop`.
- **Ctrl+C** during a run does the same and prints the resume command.
- `maef experiment run --resume <id>` continues a stopped or interrupted experiment, including one whose CLI process
  died. A finished experiment is not run again.
- `--timeout SECONDS` stops submitting after that long and exits 3. Resume it the same way.
- `--concurrency N` (default 1) sets how many runs are in flight at once.

Exit codes for `maef experiment run`:

| Code | Meaning |
|---|---|
| 0 | Finished, with no abandoned slots (or a resume of an experiment that had already finished) |
| 1 | Stopped (the cost ceiling, a refused run, a stop from elsewhere, Ctrl+C during the run), finished with abandoned slots, the cost was declined, or an API or file error |
| 2 | Invalid spec, or wrong arguments (both a spec and `--resume`, or neither) |
| 3 | `--timeout` elapsed |
| 130 | Ctrl+C at the cost prompt. Nothing is created |

At the cost prompt, a closed stdin counts as a decline. The CLI prints `no answer (stdin closed); pass --yes to run
non-interactively`, creates nothing and exits 1. Scripts should pass `--yes`.

## When an experiment stops on a configuration failure

A configuration failure repeats on every attempt: a provider refuses the key or a setting, a sandbox profile cannot
start, or the agent definition no longer matches its digest. The scheduler does not retry these runs. When two slots
end with the same reason, the experiment stops with that reason. The stop line is followed by a hint:

```text
stopped: provider_auth_failed: the provider refused the call (401, 403 or an early 400): check the API key and settings
resume with: maef experiment run --resume tdd-factors
```

The command exits 1. To continue:

1. Read the hint and fix its cause. For a key, export the corrected value in the worker's terminal, because the worker
   reads model keys from its own environment. Restart the worker if it was already running.
2. Resume the experiment with the same command: `maef experiment run --resume <id>`.

On resume, the slots abandoned for a configuration failure get a fresh attempt. Slots that used up their infrastructure
attempts stay abandoned. If the cause is still there, the experiment stops again after two more endings.

Grading: after each finished run, the CLI grades it on this machine, the way `maef bench run` does. Grading needs
`podman` or `docker` locally. Without one, the run is still recorded, but it gets no `hidden_pass_rate` score, and the
CLI prints a `grading failed` line for it. `--no-grade` skips grading altogether.

## The harness comparison

`experiments/examples/harness-comparison.yaml` compares the three harnesses (MAEF's own loop, Deep Agents and Strands)
with one model. The arms differ only in `runtime.harness`, and the spec lists every other factor as fixed. See
[HARNESSES.md](HARNESSES.md#running-the-comparison) for the design. The run makes paid model calls, so it waits for
the owner's approval of the model (`examples/model-profiles/openrouter-harness.yaml`).

The key goes in `~/.config/maef/openrouter.key`, as the bare key with mode 600. The script refuses a file with
control characters, such as a pasted terminal marker. Then run the pilot first:

```bash
scripts/run-harness-comparison.sh --pilot     # 9 runs, $0.30 ceiling
scripts/run-harness-comparison.sh             # 135 runs, $1.50 ceiling, after the pilot looks right
```

The script starts a fresh project and API under `runs/harness-comparison-<date>-<suffix>/`, and the directory must
not exist yet. It checks the factors (`plan` must print `factors under test: harness`), prints the estimate, runs
the experiment and writes the report to `docs/experiments/<date>-harness-comparison.md` (for the pilot,
`docs/experiments/<date>-harness-comparison-pilot.md`). Environment:
`MAEF_PORT` (default 8765), `CONCURRENCY` (default 2) and `MAEF_CONTAINER_RUNTIME` (podman, docker or nerdctl,
detected by default).

**Cost.** The ceilings are $0.30 for the pilot and $1.50 for the full run. The worst case, where every run uses its full
budget, is $0.25 for the pilot and $3.78 for the full run. The expected spend is about $0.03 and $0.45. That expectation
is extrapolated from the reasoning-effort pilot, and the external harnesses may use more tokens than that, so check
`maef experiment estimate` and `maef experiment status` as the run goes.

**Unpinned images.** The Deep Agents and Strands images are built locally, so their tags are not pinned by digest. The
script sets `MAEF_ALLOW_UNPINNED_IMAGES=1` for that reason. A shipped image is pinned by digest and does not need the
variable (see the harness rules in [HARNESSES.md](HARNESSES.md)).

## Metrics

Each run is scored with the metrics in the registry when it finishes, and the scores are stored per metric and version.
`maef metrics list` shows them, with the version, group, unit, direction and description. It runs locally and needs no
token.

```bash
maef metrics list                                          # the registry: name, version, group, unit, better
maef metrics rescore --run <run-id>                        # score one finished run again
maef metrics rescore --experiment <id> --metric success    # one metric, every finished run of the experiment
```

`rescore` needs `MAEF_API_URL` and a token with `experiments:write`. It calls no model and starts no sandbox. Older
rows are kept. It exits 1 and prints each failed metric if any metric could not be scored.

In `maef experiment report`, each metric is labelled with the registry version it was read at, for example
`tokens_total@1`. After a metric's version is bumped, the next report or rescore writes the new version. The old rows
stay in the store. `GET /api/v1/runs/<id>/scores` returns the latest version of each metric, and
`?all_versions=true` returns every stored version.

## Exporting an experiment

`maef experiment export` writes a finished experiment as a bundle that opens without MAEF: JSON, JSONL, CSV, YAML and
Markdown, plus the run artifacts as their original bytes. The layout is in
[packages/contracts/CONTRACTS.md](contracts.md) ("Experiment export"). It needs a token with `read`:

```bash
maef experiment export <id> -o exports/<id>.tar.gz     # one file, exactly as the server built it
maef experiment export <id> -o exports/<id>/           # unpacked into a new or empty folder
maef experiment export <id> -o out.tar.gz --allow-running   # partial bundle of an experiment still running
```

The export is deterministic: exporting the same experiment again gives identical bytes. An experiment that never ran
exits 2, and so does an unfinished one unless you pass `--allow-running`.

Every bundle also holds `ro-crate-metadata.json` (RO-Crate 1.1, with the provenance of each run, the scoring and the
report) and `CITATION.cff`. To name the author and set the licence, pass them when you export:

```bash
maef experiment export <id> -o exports/<id>/ \
  --author-name "Ada Lovelace" --author-orcid 0000-0002-1825-0097 \
  --author-affiliation "Analytical Engines" --license MIT
```

`--author-orcid` and `--author-affiliation` need `--author-name`, and the ORCID must be a valid iD. Otherwise the export
exits 2. `--license` takes an SPDX id or an http(s) URL. Without it, the bundle uses the project's licence
(Apache-2.0).

The author is only the person you name. MAEF does not read your name, email or ORCID from git config, your OS user or
the environment. Without `--author-name`, the bundle names no person, and `CITATION.cff` cites "The MAEF Authors".

To validate the crate, unpack the bundle into a folder and run the RO-Crate validator on it. The `dev` group installs it:

```bash
uv run rocrate-validator validate --profile-identifier ro-crate-1.1 --requirement-severity required exports/<id>/
```

The validator reports every failing check. The test suite runs the same profile and level when `roc-validator` is
installed.

To check a bundle, unpack the tarball into an empty folder, then run the checksums from inside the experiment's folder:

```bash
mkdir check && tar -xzf exports/<id>.tar.gz -C check
cd check/<id> && sha256sum -c SHA256SUMS
```

Every file should print `OK`. A changed file fails the check.

If a file holds the value of a secret the exporter can see (a key from an `env:NAME` profile reference, or any variable
named like a key or token), the export is refused and names the files, never the value. Nothing is written. Pass
`--redact` to replace those values with `[REDACTED]`. The bundle's README then lists the redacted files, and the
checksums cover the redacted files. Redaction only covers values the exporting process can see.

## Finding experiments and runs

`maef experiment list` and `maef runs search` take the same filters: `--agent`, `--model`, `--family`, `--metric`,
`--since` and `--until` (UTC days, `YYYY-MM-DD`). `runs search` adds `--arm`, `--experiment` and `--ending`, where
`--ending` is `agent`, `infrastructure`, `configuration` or a terminal reason. The filters combine with AND.
`--limit` and `--offset` page the results, newest first. `--json` prints the records.

```bash
maef experiment list --family arith --metric accuracy            # experiments on a task family that score accuracy
maef experiment list --model openrouter-harness --since 2026-12-01 --limit 10
maef runs search --agent research-analyst@tight --ending infrastructure   # lost runs of one variant
maef runs search --ending configuration --since 2026-12-01 --json          # deterministic rejections, as JSON
```

`experiment list` prints each experiment's arm and run counts, and its headline (the first comparison of its newest
stored report, or the comparison for the `--metric` given). The headline is blank until a report is stored. A date
that is not `YYYY-MM-DD` exits 2. A search with no match exits 0 and prints `[]` with `--json`.

