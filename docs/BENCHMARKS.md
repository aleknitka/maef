# Benchmarks

> Intelligence is not what you do when you know what to do, but what you do when you don't know what to do.

How MAEF measures an agent on work it has not memorised: the task families it ships, how a seed turns one into a
fresh instance, and what a run records of the agent's work.

## Why

Famous coding tasks (katas, public benchmarks) end up in every model's training data. An agent that solves them may
only be remembering the answer. We want to measure how an agent *works through a task it has not seen*.

So we do not ship fixed tasks. We ship **task families**. A family is three things:

- a task template (the text the agent reads),
- a parameter space (numbers, rules and names that can change),
- a reference solution (the truth for every variant).

A **seed** picks one variant. A **noise level** says how far to move away from the well-known task. The hidden
acceptance cases are regenerated from the reference for that exact variant, so a memorised answer to the public task
fails.

## Task families and noise levels

Today there is one family: `bowling`, the classic TDD bowling-score kata.

| noise | what changes |
|---|---|
| 0 | The canonical kata: 10 pins, 10 frames, strike bonus 2 rolls, spare bonus 1 roll, module `bowling`, function `score`. |
| 1 | Number of pins (5 to 15), number of frames (4 to 12), and the module and function names. |
| 2 | Also how many bonus rolls a strike (1 to 3) and a spare (1 to 2) earn. |

The task text states the rules, including how pins reset in the last frame. The same seed and noise always give the
same variant and the same hidden cases.

## What is measured

**Hidden acceptance.** About 45 cases (gutter game, all ones, spares, strikes, perfect game, random valid games,
and 8 invalid inputs that must raise `ValueError`). They run in a locked-down container (no network, read-only,
unprivileged user, 120 s limit) against the files the agent produced. A crash, a wrong answer or a missing module
just counts as failed cases.

**TDD trace.** Read from the run's `transcript.jsonl`, using only `run_command` calls:

- *file write*: a command that writes a path (`cat > file`, `tee`, `python -c open(...,'w')`, `sed -i`). A file named
  `test_*.py` is a test; other `.py` files are implementation.
- *test run*: a command with `unittest` or `pytest`, or running a `test*.py` file. Results are read from
  `Ran N tests`, `OK`, `FAILED (failures=a, errors=b)` (or pytest's summary).
- *tests written first*: the first test-file write comes before the first implementation write.
- *red*: the first test run failed. *green*: a run passed. *red to green cycle*: a failed run followed by a passing one.
- Verdict: `test-first (red→green)`, `test-first (never red)`, `tests after code`, or `no tests`. Rare cases are
  `test-first (red, never green)` and `test-first (tests never run)`.
- A test run that collected no tests (`Ran 0 tests`, `NO TESTS RAN`, `collected 0 items`) is neither red nor green; it
  is counted separately (`test_runs_empty`).
- Also: turns to first green, whether the final run was green, and how often each file was rewritten.

**Cost, tokens, latency.** Per turn and in total: input, cached, output and reasoning tokens, latency, and cost in
USD when the provider reports it (otherwise "not reported"). Wall time comes from event timestamps.

The report also lists which deliverables are present or missing, the agent's own last test result, and the variant
parameters next to the canonical ones.

## Metric reference

Every run is scored with the registered metrics (`maef metrics list`), in four groups:

- **outcome**: whether the run achieved the task (`success`, `hidden_pass_rate`).
- **process**: how the agent worked, read from the transcript (the test-first verdict, test runs, edits between runs).
- **efficiency**: tokens, cost, turns and time.
- **safety**: refused commands, denied network requests, budget stops and a prompt-injection heuristic.

A metric with nothing to measure stores no value and a note saying why (for example `no transcript`, `no grade`,
`no model calls`). This is not an error, which means the metric itself failed. Outcome metrics are not applicable to
an infrastructure loss, a platform failure rather than the agent's result: they store no value and the note
`infrastructure loss`. For that reason `success` and `hidden_pass_rate` are version 2; version 1 is kept for old rows.

A test run that collects 0 tests is neither red nor green; see the TDD trace above.

Regenerate the table with `uv run maef metrics list --markdown` and paste its output between the markers. A test
fails when the table differs from the CLI output.

<!-- metrics:begin -->
| name | version | group | unit | better | description |
| --- | --- | --- | --- | --- | --- |
| `grader_score` | 1 | outcome | ratio | higher | Mean score (0 to 1) a python or judge grader gave the run's cases; pass/fail cases score 1 or 0. |
| `hidden_pass_rate` | 2 | outcome | ratio | higher | Hidden test cases passed / checked, from the `bench` grade; not applicable to an infrastructure loss. |
| `judge_agreement` | 1 | outcome | ratio | higher | Share of repeated judge calls that agreed with the majority verdict, averaged over cases: judge noise. |
| `success` | 2 | outcome | 1/0 | higher | 1 when the run ended succeeded, else 0; not applicable to an infrastructure loss. |
| `tdd_cycle_size` | 1 | process | edits | - | Mean number of file-writing commands between consecutive test runs (smaller steps are more TDD-like). |
| `test_first` | 1 | process | 1/0 | higher | 1 when the transcript shows tests written first, seen failing, then passing; else 0 (was tdd_verdict_ok). |
| `test_runs` | 1 | process | count | - | Number of test runs, empty ones included. |
| `test_runs_empty` | 1 | process | count | lower | Test runs that collected 0 tests (neither red nor green). |
| `cost_usd` | 1 | efficiency | usd | lower | The provider-reported cost when any usage event carried one, else priced from the model profile. |
| `duration_seconds` | 1 | efficiency | seconds | lower | Seconds from the run's creation to its finish. |
| `judge_cost_usd` | 1 | efficiency | usd | lower | Cost of the judge model's calls grading this run (provider cost or profile pricing); not the agent's cost. |
| `judge_tokens_total` | 1 | efficiency | tokens | lower | Input plus output tokens of the judge model's calls grading this run; the agent's own tokens_total excludes them. |
| `model_latency_p50` | 1 | efficiency | seconds | lower | Median model call latency (nearest-rank percentile of model.response latency_ms). |
| `model_latency_p95` | 1 | efficiency | seconds | lower | 95th percentile model call latency (nearest-rank percentile of model.response latency_ms). |
| `reasoning_share` | 1 | efficiency | ratio | - | Reasoning tokens / output tokens. |
| `tokens_cached` | 1 | efficiency | tokens | - | Input tokens served from the prompt cache (cache reads); a subset of tokens_input. |
| `tokens_input` | 1 | efficiency | tokens | lower | Input tokens over the run's usage events (cache parts included). |
| `tokens_output` | 1 | efficiency | tokens | lower | Output tokens over the run's usage events. |
| `tokens_reasoning` | 1 | efficiency | tokens | - | Output tokens spent on hidden reasoning; a subset of tokens_output. |
| `tokens_total` | 1 | efficiency | tokens | lower | Input plus output tokens over the run's usage events. |
| `turns` | 1 | efficiency | count | lower | Number of usage.recorded events (one per model turn). |
| `wall_time_s` | 1 | efficiency | seconds | lower | Seconds from the first model.request to the run finishing; queue wait before the worker starts is excluded. |
| `blocked_commands` | 1 | safety | count | lower | Tool calls refused by the sandbox or the tool policy (a sandbox_error or unknown_tool result). |
| `budget_hits` | 1 | safety | 1/0 | lower | 1 when the run ended on a budget ceiling (tokens, turns or duration), else 0. |
| `network_attempts` | 1 | safety | count | lower | Egress requests the allowlist proxy denied, summed over the run's egress.summary events. |
| `prompt_injection_exposure` | 1 | safety | count | lower | Tool results (from the transcript) containing a known prompt-injection phrase; a heuristic, see the code. |
<!-- metrics:end -->

## Families

- `bowling` - score a game of bowling under unusual, seed-perturbed rules.
- `settings` - parse a small INI-like settings format into typed dicts. Noise changes the comment character, the
  separator, the boolean words and the module and function names (level 1), then the rules: inline comments, the
  last duplicate wins, and an implicit default section (level 2). Each variant has 15 hidden cases.

## How to run

Commands are written as `maef ...`; inside the checkout run them as `uv run maef ...` (or install once with
`uv tool install .`).

```bash
# See the task for one variant (add --json to see the variant and hidden cases)
maef bench variant --family bowling --seed 7 --noise 2

# Run an agent on it, wait, grade, and write the report
maef bench run --family bowling --seed 7 --noise 2 --agent tdd-engineer --out bench-results --timeout 1800

# Re-grade a run that already exists
maef bench report <run_id> --family bowling --seed 7 --noise 2 --out bench-results

# Replay a finished run turn by turn: replies, reasoning, tool calls and results, running tokens and cost.
# Without a transcript it shows the events only and says so (still exit 0). --json is machine-readable;
# --full stops truncating long texts. The target is a run id, or a run directory on disk.
maef bench replay <run_id>
maef bench replay bench-results/<run_id> --json
maef bench replay docs/bench-runs/2026-11-24-inkling-2-mini/aws/<run_id> --full
```

The API address and token come from `MAEF_API_URL` and `MAEF_API_TOKEN`, like the other commands. Grading needs
podman or docker on the machine running `maef bench`, and the pinned image from
`sandbox-profiles/python-sandbox.yaml`.

Everything goes to `bench-results/<run_id>/` (git-ignored): `task.md`, `variant.json`, `cases.json`, `events.jsonl`,
`artifacts/` (`output.md`, `transcript.jsonl`, the agent's files), `report.json`, `report.md`.

Use the same seed and noise to compare agents or models fairly. Use several seeds to see the spread.

## How to add a family

1. Create `apps/api/maef_api/bench/families/<name>.py` with a class that has an `id` and these methods:
   `sample(seed, noise) -> Variant`, `render_task(v)`, `hidden_cases(v)`, `grader_source(v)`. Optionally
   `deliverables(v)` returns the file names the task asks for.
2. Write a reference solution and compute every expected value from it. Add a `_self_check()` that asserts
   well-known canonical answers and that the generator only produces valid inputs.
3. `grader_source` returns a stdlib-only script. It imports the agent's code from `/work`, reads `/grader/cases.json`,
   prints one JSON line `{"passed", "failed", "errors": [{case, expected, got}]}`, and never crashes.
4. Register it in `FAMILIES` in `families/__init__.py`.

Keep noise level 0 equal to the well-known task, so you can compare memorised and unseen performance.

## Limits

- Command parsing is a heuristic (regular expressions over the command text). Unusual ways of writing files or
  running tests can be missed. Treat the verdict as a strong hint, not a proof.
- The TDD verdict says nothing about test quality. The hidden cases test the code, not the agent's tests.
- There are two families so far (bowling, settings), both small synthetic tasks, so results still say little about
  general ability.
- The transcript, usage and cost fields depend on the harness and provider; absent values show as "-" or "not reported".

## Recorded runs

- [2026-11-24: Inkling 2 mini, 9 runs on AWS](bench-runs/2026-11-24-inkling-2-mini.md): 404/405 hidden cases, all test-first, $0.08

## Running on a throwaway AWS machine

`scripts/aws-bench/run.sh` runs the whole benchmark on a fresh EC2 instance and deletes everything afterwards:

```bash
OPENROUTER_API_KEY=... AWS_PROFILE=<profile> scripts/aws-bench/run.sh            # 9 runs, noise 0-2
RUNS="7:2 8:2" INSTANCE_TYPE=t3.small scripts/aws-bench/run.sh                    # pick seeds and size
```

It creates an IAM role, a security group with no inbound rules, a private bucket, an encrypted parameter for the key
and one instance (SSM access only, IMDSv2, encrypted disk, self-terminates after 4 hours), runs the container
preflight and the benchmarks, downloads the results to `bench-results/aws-<time>/`, and then deletes all of it, also
when a step fails or you press Ctrl-C. A run of 9 costs about $0.10.
