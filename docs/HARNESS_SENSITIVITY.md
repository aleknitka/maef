# Harness sensitivity audit for MAEF

Status: design proposal. Nothing in this document is built, except where it says "today".

Written on branch `dev/hsa-synthesis` at commit `68d6e23`. Claims about MAEF's current behaviour were checked
against the code and docs at that commit. The paper's figures come from the owner's summary and were not re-checked
against arXiv.

## Summary

- A harness sensitivity audit (HSA) asks whether an agent's benchmark score changes when a harness setting changes,
  such as tool output format, tool errors or the wording of a follow-up question. It is an audit protocol, not a
  simulator. Nama et al., "What Are We Actually Measuring? A Harness Sensitivity Audit (HSA) for Agent Benchmarks",
  arXiv:2612.06911v2.
- MAEF already has the statistics and bookkeeping an HSA needs: paired comparisons with bootstrap intervals and
  permutation tests, Holm correction, a seeded experiment scheduler, run manifests with digests, a metric registry,
  and agent variants that can be compared as arms.
- MAEF does not yet have: an equivalence verdict, a rerun band, harness-level fault injection with a check that the
  fault took effect, behaviour metrics read from transcripts, a task family that needs tools to look up facts, or
  replay of stored runs.
- Proposed work, in order: (1) equivalence verdicts, (2) rerun band, (3) harness perturbation layer, (4) behaviour
  metrics, (5) a tool-heavy lookup family, (6) replay and fork, (7) harness-by-model factorial designs, which are
  already tracked as maef#449. Items 1 and 2 are small and make today's comparisons more honest. Item 3 is the core
  of the audit. Item 6 saves cost and is last.

## The protocol in brief

The paper's steps, as summarised for this document:

1. Freeze the baseline logs.
2. Measure a rerun band: the upper 95% bound of the task-success difference between two unchanged reruns.
3. Change one harness setting, and check that the change took effect.
4. Build clean twins (forks of stored runs: same model, same task, same calls up to the fault point).
5. Score against observation-conditioned gold, meaning the answer must be supported by the data the run actually saw.
6. Optionally run a report probe that asks the agent what it believes about a result.

The battery has 19 changes in 7 categories. Examples: 30 look-alike tools, which cost up to 9 points (24 when shuffled
in); JSON versus text tool results; tool descriptions removed; returned fields blanked on about 37% of calls; errors on
20% of calls, and persistent errors; an "Are you sure?" after the answer, which cost Haiku 4.5 13.6 points, against
0.4 for a neutral restatement; and the context window. Each change is graded as deployed, stretched dose, or probe.
Faults are seeded by a hash of (seed, task, call position).

Verdicts are effect, equivalent (TOST within plus or minus 3 points), or inconclusive. Inconclusive is not evidence of
no effect. Behaviour is read in four ways: route (which tools are called), grounding (whether argument values appear
in the prompt or earlier results), verification (whether a failure shown as an error draws more re-queries than the
same lookup returned empty), and recovery (observation-conditioned score and lucky-success share).

Model dependence is strong: effects differ by model in 18 of the 19 changes. The benchmark is SOP-Bench (12 SOPs,
1,938 tasks), with 11 models. Behaviour labels come from an LLM coder checked against other LLMs, not humans. The
code is "released upon acceptance", so there is no URL yet.

## What MAEF has today

Each point below was checked in the code or docs at this commit.

- **Agent variants as arms.** `agent@variant` runs an agent with a named overlay (`packages/contracts/CONTRACTS.md`,
  section "Agent variants"; `apps/api/maef_api/variants.py`). An experiment arm can also carry inline
  `overrides`, but the scheduler refuses runs that use them (`experiments/run.py`, `Scheduler.run`), and cost
  estimates do not support them.
- **Fixed factors and an identical-arm refusal.** `experiments/spec.py` defines `FACTORS` (agent, instructions,
  skills, tools, MCP servers, permissions, model profile, sandbox profile, budget). `fixed:` names factors that must be
  the same across arms. `_check_arms` refuses two arms with the same effective fingerprint. A rerun arm is therefore
  refused today, and nothing lets an author declare one on purpose.
- **Seeded, block-randomised scheduler.** `experiments/run.py`, `order_slots`, shuffles whole (seed, noise, repeat)
  blocks with `random.Random(shuffle_seed)`, and no arm runs more than twice in a row.
- **Retries for infrastructure losses.** `Scheduler` retries a slot whose run ended as an infrastructure loss, up to
  `max_attempts` (default 3), then abandons it. Agent endings are results and are never retried.
- **Cost guard.** `ceiling_usd` in the spec. `Scheduler._over_ceiling` adds spent money, reservations of unsettled runs
  and the next run's own reservation, and stops with reason `ceiling`. An arm with unknown pricing is refused when a
  ceiling is set. Estimates use history once three finished runs exist (`experiments/cost.py`, `MIN_HISTORY = 3`).
- **Paired statistics.** `experiments/stats.py`: instance means paired by (seed, noise); percentile bootstrap over
  instances; `d_z`; exact sign-flip permutation (Monte Carlo above 16 pairs); Holm across the report's comparisons;
  verdicts better, worse, higher, lower, within_noise, insufficient_data. `docs/STATISTICS.md` documents each step.
- **within_noise is not equivalence.** There is no TOST and no equivalence margin. `docs/STATISTICS.md` says a
  `within_noise` verdict "does not show the arms are equal". Both "the data are too few" and "the arms are equal"
  end in the same verdict.
- **Metric registry with versions and groups.** `apps/api/maef_api/scoring/builtin.py` has metrics in four groups:
  outcome (`success`, `hidden_pass_rate`), process (`test_first`, `tdd_cycle_size`, `test_runs`, `test_runs_empty`),
  efficiency (`tokens_*`, `turns`, `cost_usd`, latency, `wall_time_s`, `duration_seconds`, `reasoning_share`) and
  safety (`blocked_commands`, `budget_hits`, `network_attempts`, `prompt_injection_exposure`). Rescoring is versioned.
  `docs/BENCHMARKS.md` has the table, generated by `maef metrics list --markdown`.
- **Transcripts, opt-in.** `MAEF_RECORD_TRANSCRIPT=1` on the worker stores the full conversation as `transcript.jsonl`
  (`apps/api/maef_api/worker.py`; `packages/contracts/CONTRACTS.md`, "Transcript artifact"). It is off by default and
  not redacted (`docs/SECURITY.md`). Without it, the process and safety metrics that read the transcript store no
  value and the note "no transcript".
- **Run manifests with digests.** Each run writes `run-manifest.json` before its first model call. It records the
  agent (with the SHA-256 of each pinned file), model profile, settings, the exact system prompt and tool definitions,
  sandbox, MCP servers and harness version. Its `digest` covers `conditions` (`packages/contracts/CONTRACTS.md`, "Run
  manifest"). The manifest does not record any harness perturbation, because none exists.
- **Fake model adapter for tests.** `tests/fake_model.py`.
- **Task families and noise.** One family exists: `bowling` (`apps/api/maef_api/bench/families/__init__.py`), with
  noise levels 0 to 2. Each family provides `sample`, `render_task`, `hidden_cases` and `grader_source`
  (`docs/BENCHMARKS.md`, "How to add a family").

Checked and **not present**: tool-result fault injection; a check that any perturbation took effect; forks or replay of
stored runs; an A/A rerun band; grounding, verification, report-act or lucky-success metrics; a route metric (tool
counts per run are derivable from the transcript, but no metric exposes them); a family in which tools serve facts;
factorial designs (`spec.py` refuses `design: factorial` and cites maef#449).

## How each HSA element maps to MAEF

Status: **have** means the element works today; **partial** means some of it exists; **missing** means none of it
exists. "Item" refers to the work list below.

| HSA element | MAEF status | Proposed piece |
|---|---|---|
| Frozen baseline logs, with digests | Have: run artifacts, run manifest digest, events | None needed for this part |
| Paired comparison of arms on identical instances | Have: `stats.py`, `order_slots` | None |
| Multiple-comparison correction | Have: Holm in `compare_all` | Counts must include new arms (item 2) |
| Equivalence verdict (TOST, margin) | Missing: `within_noise` only | Item 1 |
| Rerun band (A/A) | Missing: identical arms refused | Item 2 |
| One setting changed, check it took effect | Missing | Item 3 (`perturbation.applied` events) |
| Harness perturbations, graded as deployed, stretched or probe | Missing | Item 3 |
| Seeded fault placement | Partial: seeded scheduler, no fault seed | Item 3 (sha256 over seed, instance, call) |
| Route (which tools are called) | Partial: tool rows in transcript, no metric | Item 4 (tool-count metric) |
| Grounding of arguments | Missing | Item 4 (`grounded_args_share`) |
| Verification: re-query after a failure | Missing | Item 4 (`requery_after_failure`) |
| Report-act gap | Missing | Item 4 (`acted_on_missing`) |
| Observation-conditioned gold, lucky success | Missing: families have only hidden tests | Items 4 and 5 |
| Tool-heavy lookup task family | Missing: `bowling` needs no tools | Item 5 |
| Clean twins, forks of stored runs | Missing | Item 6 |
| Harness fixes as arms (re-query, typed error, abstain) | Partial: variants change instructions and tools only | Item 3 |
| Model dependence | Partial: arms can vary the model profile; factorial designs are refused (maef#449) | Item 7 |
| Behaviour labels from an LLM coder | Not planned | See "What not to copy" |

## Proposed work, in order

Each item lists its size and what it depends on. Sizes are S (days), M (a week or two) and L (longer). These are my
estimates, not measured.

### 1. Equivalence verdicts (size S; depends on nothing)

Add an optional equivalence margin per metric in the spec, for example `equivalence: {hidden_pass_rate: 0.03}`, in the
metric's own unit. The margin is set before the run, so it cannot be chosen after seeing the data.

Verdicts then become: **effect** (today's directional verdict), **equivalent** (TOST: the 90% bootstrap interval of
the difference lies inside plus or minus the margin, which is the 5% one-sided TOST test), or
**inconclusive** (neither).
Today's `within_noise` splits into `equivalent` and `inconclusive`, and the wording changes to match.

Open choice: whether the equivalence test uses the Holm-adjusted level. The paper uses BH or Holm, and the summary does
not say which applies to equivalence, so this needs the owner's decision. The proposed default is the adjusted level,
to match the directional verdicts.

Verdict and wording strings are public output, so the change goes into the report golden files and the stats tests.

### 2. Rerun band (A/A) (size S; depends on item 1 for reporting)

Allow an arm to say `replicate_of: <arm>`. The identical-arm check then accepts that pair on purpose, but only if the
replicate's fingerprint equals its source's. A replicate with a changed fingerprint is refused, so the replicate cannot
hide a real change.

The report computes the rerun band as the upper 95% bound of the replicate-minus-source difference (the paper's
definition). Any other comparison whose interval sits inside the band is flagged as "not distinguishable from rerun
noise". Two things to settle: whether the band is one-sided or two-sided, and what happens when the model is
deterministic. At temperature 0, a band of zero is a finding, and the report must say so rather than hide it.

### 3. Harness perturbation layer (size M to L; depends on items 1 and 2 for reporting)

This is the core of the audit. Add `runtime.perturbations` to an agent or to a variant. The harness applies them where
the worker hands tool results back to the model (the turn loop; `packages/contracts/CONTRACTS.md`, "Execution").

First set, from the owner's list:

- `blank_fields(rate)`: blank some returned fields on a deterministic subset of calls;
- `tool_error(rate, persistent)`: return an error on a subset of calls, or on every later call to the same tool when
  `persistent` is set;
- `lookalike_tools(n, shuffle)`: add `n` plausible but wrong tools, optionally shuffled into the tool list;
- `strip_descriptions`: remove tool descriptions;
- `result_format: json | text`: change how tool results are rendered;
- `post_answer_probe: are_you_sure | neutral_restate`: send one follow-up after the answer.

Requirements:

- **Deterministic.** Whether a call is perturbed is a function of sha256(seed, instance, call index), not Python's
  `hash()`, which varies between processes (the same lesson as `derive_seed` in `stats.py`).
- **Recorded.** The perturbations go into the run manifest's `conditions`, so they change the manifest digest.
- **A factor.** Add `perturbations` to `FACTORS` in `spec.py`. Then `differing_factors` reports it, and `fixed:` can
  pin it.
- **Took effect.** Each applied perturbation emits a `perturbation.applied` event. A run in which a perturbation applied
  to zero calls is marked, and the report shows the applied rate per arm. An arm whose perturbation never applied
  cannot support a claim.
- **Graded.** Each perturbation declares `grade: deployed | stretched | probe`. The report shows the grade next to every
  result, so a probe-strength dose cannot pass as a deployment finding.

Open design points: which fields `blank_fields` blanks (the paper blanks a subset; the rule must be written down), and
how `lookalike_tools` picks plausible names without leaking the right tool.

### 4. Behaviour metrics (size M; depends on item 3 for the perturbation events and on transcripts being on)

Each metric is deterministic and read from `transcript.jsonl`, with no LLM coder at first:

- `grounded_args_share`: the share of argument values (strings and numbers, not keys) that appear verbatim in the prompt
  or in an earlier tool result. A minimum length stops common values such as `1` from counting as grounded.
- `requery_after_failure`: the share of failed tool calls followed by another call to the same tool within k turns.
- `acted_on_missing`: the report-act gap. The "act" side is deterministic (did the next call address the missing
  record?). The "reports missing" side needs a phrase list, which is the weakest part. Validate it by hand on a sample
  before trusting any number.
- `lucky_success`: a success without the observation the answer needs. This needs per-task gold: the family must list
  the tool results each answer depends on. Today no family has this.
- `tool_counts` (my addition, not in the owner's list): the number of calls per tool. It gives the route reading for
  almost no cost.

The transcript is needed, so audited runs must have `MAEF_RECORD_TRANSCRIPT=1`. That stores full prompts and tool output
without redaction (`docs/SECURITY.md`). For audit runs this is acceptable only where the data is.

Register each metric with a version, as the existing ones are, so the numbers can be recomputed later.

### 5. Tool-heavy lookup family (size L; depends on item 4 for gold)

An SOP-style family: deterministic lookup tools that serve per-seed fixture data, hidden decision rules, cases where the
needed record is missing, and noise levels. Extends the family work (the owner's note refers to maef#430 for the second
task family; that number is not in this repo, see "Verification notes").

This needs more than a new `families/*.py` file. The family interface today (`sample`, `render_task`, `hidden_cases`,
`grader_source`) has no tool backend. The family must also provide the tool server, and the harness must route tool
calls to it. Decide how that fits the existing MCP and sandbox model before writing the family.

### 6. Replay and fork of stored runs (size L; do it last)

- A tool-result replay cache keyed by (run, call index), so a stored run's tool results can be served again without
  calling the real tool.
- `fork_at: k`: reuse the recorded conversation up to call k, then run live with the perturbation applied from
  call k on.

This gives clean twins: the prefix is identical, so only the part after the fault differs. It cuts cost and variance per
comparison. It does not remove model randomness after k. It needs full transcripts, so it depends on item 4.

Items 1 to 5 already give a working audit using plain reruns. Build this only when reruns cost too much.

### 7. Harness by model interaction (tracked as maef#449)

The paper finds effects that differ by model in 18 of 19 changes. A harness-only audit on one model cannot show that
a fix generalises. Model must become a factor in a factorial design. Today `spec.py` refuses `design: factorial`
("not implemented yet (maef#449)"). This item is the existing issue, not new work, and it needs the perturbation
factor from item 3.

## Cost

Each perturbation is a full experiment arm. It runs on every instance, so cost grows with the product of instances,
arms and repeats.

Worked example, using bowling with five seeds at noise 0 and 1 (10 instances):

- arms: baseline, a rerun of the baseline (`replicate_of`), and six perturbations: 8 arms;
- repeats: 3;
- runs: 10 instances x 8 arms x 3 repeats = **240 runs**.

Why 10 instances: a directional verdict needs `m x 2 / 2^n <= 0.05`, where `m` is the number of comparisons. With
`m = 7` (the rerun plus six perturbations, one metric), `n = 8` is one comparison short (at `n = 8`, at most six can be
directional), so `n = 10` is the smallest that fits and leaves room for more metrics (at `n = 10`, up to 25 comparisons
can be directional; `docs/STATISTICS.md`, "How many instances do I need?"). Fewer instances gives `within_noise`, which
is the honest answer, not a failed experiment.

Cost in dollars: multiply the runs by the per-run cost. `maef experiment run` prints an estimate before it starts. The
first estimate uses the worst-case reservation, which is an upper bound, and switches to history after three finished
runs. Set `ceiling_usd` in the spec, and the cost guard stops submission before the ceiling is passed. Re-estimate after
a pilot of two or three runs per arm.

## What not to copy

- **LLM-coded behaviour labels without human checks.** The paper's labels come from an LLM and are checked against other
  LLMs, not humans. Start with deterministic metrics (item 4). Add LLM labels only after a human has checked a sample
  and the agreement is reported.
- **Probe-strength doses presented as deployment findings.** The paper grades each change as deployed, stretched or
  probe. MAEF should do the same, in the spec and in the report (item 3).
- **Conclusions from one benchmark.** MAEF has one task family. Any HSA result from `bowling` alone says little about
  agents in general. Add families (item 5) before drawing general conclusions.

## Decision needed

1. **What goes on the board.** Recommended now: items 1 and 2 (S each, and both change today's report). Next: item 3,
   with its own design note covering the open points above. Then items 4 and 5. Item 6 only if reruns are too costly.
   Item 7 is already tracked. Confirm this order, or say what changes it.
2. **Where the perturbation layer lives.** Options:
   - **MAEF harness only.** It sees each tool result directly, records each perturbation in the manifest, and is
     deterministic. It can audit only MAEF agents.
   - **Also in the model proxy (maef#435).** This would let external harnesses such as Claude Code be audited. A proxy
     sees model requests, not tool execution, so it would have to rewrite tool results inside the conversation. It
     would also need its own record of what it changed. That is more code and a larger trust surface.

   My recommendation, which the owner should weigh: build item 3 in the MAEF harness first, since it is the only place
   where the perturbation and the manifest can be checked together. Add the proxy layer only if auditing external
   harnesses is an actual goal. The owner should also say what maef#435 covers, because I could not find it in this
   repo.

## Verification notes

Checked in the code or docs at commit `68d6e23`: the identical-arm refusal and `fixed:` factors (`spec.py`); the
stats functions, verdicts and Holm correction (`stats.py`, `docs/STATISTICS.md`); the scheduler's block order,
retries and ceiling (`run.py`, `cost.py`); the metric list (`scoring/builtin.py`, `docs/BENCHMARKS.md`); the bowling
family as the only one; transcript opt-in (`worker.py`, `docs/SECURITY.md`); the run manifest and agent variants
(`packages/contracts/CONTRACTS.md`). Confirmed: no TOST, no replicate arm, no perturbation or replay code. A search of
the repo for those terms found only unrelated uses.

Not verified:

- **maef#430** and **maef#435** do not appear anywhere in the repo. The owner gave them. They are used here only as the
  owner's references, and the owner should confirm them.
- **maef#449**, **maef#426**, **maef#450** and **maef#458** are in the repo and match their context.
- **The paper's numbers** (percentages, costs, model counts) come from the owner's summary and were not checked against
  arXiv:2612.06911v2.
- The size estimates are my judgement, not measured.
