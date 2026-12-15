# Bring your own task

A task suite is a folder of files that turns your own problem into an experiment. Put it under `tasks/` in your
project, name it as the experiment's `task.family`, and MAEF runs every arm on your cases and grades the answers.
You write no Python and need no container. The suite replaces nothing built in: `bowling`, `settings` and `demo` still
work, and a suite may not reuse their names.

A worked example is in `examples/tasks/capitals/`: twenty public geography questions graded with `exact`.

```text
tasks/
  capitals/
    task.yaml      what to ask and how to grade it
    cases.jsonl    one case per line: the inputs and the expected answer
```

## Start in one minute

1. Scaffold a suite with the grader you need:

   ```bash
   maef task new mytask --grader exact
   ```

2. Edit `tasks/mytask/task.yaml` (the question and the grader) and `tasks/mytask/cases.jsonl` (one case per line).
3. Check the suite:

   ```bash
   maef task lint mytask
   ```

4. See the exact text an agent gets for one seed:

   ```bash
   maef task preview mytask --seed 1
   ```

To start from a finished example instead, copy `examples/tasks/capitals/` into `tasks/`.

## Commands

| Command | What it does | Key flags |
|---|---|---|
| `maef task new ID` | Writes `tasks/ID/task.yaml` and `cases.jsonl` with a starting template. | `--grader` (one of the six graders), `--dir` |
| `maef task lint ID\|PATH` | Checks a suite and lists every problem. | `--json`, `--dir` |
| `maef task preview ID\|PATH` | Shows the task text an agent gets for a seed, and the expected answers. | `--seed`, `--noise`, `--dir` |
| `maef task import ID FILE` | Makes a suite from a local CSV or JSONL file. | `--input`, `--expected`, `--id`, `--tags`, `--grader`, `--delimiter`, `--force`, `--dir` |

`--dir` sets the tasks folder. By default it is `tasks/` under the project root: the folder named by `MAEF_HOME`, else
the nearest parent directory that holds a `maef.toml`, else the current directory.

`maef task lint` exits 0 when the suite is clean. It exits 1 when there are problems. Each problem prints as
`file:line`, the message, and a `fix:` line. Add `--json` for a machine-readable report with an `ok` flag and a list of
`problems`.

## Import an existing dataset

To turn a table you already have into a suite, use `maef task import`:

```bash
maef task import qa data.csv --input question --expected answer
```

- Only local files are read. The command never fetches a URL. The file is CSV or JSONL.
- `--input` names the columns that become prompt fields. Use a comma to list more than one.
- `--expected` names the column with the expected answer.
- `--delimiter` sets the CSV delimiter. The default is a comma.
- `--id` names the column that holds the case id. Without it, ids are numbered.
- `--tags` names a column of tags. Split tags on `;` or `|`.
- Column names must be letters, digits and underscores.
- `--grader` takes only `exact`, `contains`, `number` or `choice`. Other graders need a hand-written `task.yaml`.
- An existing suite folder is not overwritten unless you pass `--force`. `--force` replaces the two files only.
- The command runs lint on the new suite and reports its problems.

## task.yaml

| Key | Required | Meaning |
|---|---|---|
| `id` | yes | Must equal the folder name. Lowercase letters, digits and hyphens, no leading, trailing or doubled hyphen, at most 63 characters. |
| `description` | yes | One or two sentences, shown to the agent at the top of the task. |
| `prompt` | yes | The question, with `{field}` placeholders filled from a case. |
| `instructions` | no | Text shown before the prompt (plain text, no placeholders). |
| `answer_format` | no | A sentence telling the agent how to write the answer (plain text). |
| `grader` | yes | `type` and its options. See the table below. |
| `noise` | no | A list of prompt templates, one per noise level (at most 10). Level 0 is `prompt`; level 1 is `noise[0]`, and so on. |
| `cases_per_run` | no | How many cases one run answers. Default 1. |
| `metrics` | no | Metric names for your own notes. The experiment spec's `metrics:` decides what is reported. |

Placeholders are plain names only: `{country}` works, `{country.name}`, `{a[0]}`, `{a!r}` and `{a:>5}` are refused. Write
a literal brace as `{{`. A value that is not a string is written as JSON. `{expected}` is refused, so a prompt cannot
show the answer. Every placeholder must exist in every case.

## cases.jsonl

One JSON object per line. Blank lines are skipped.

```json
{"id": "c01", "country": "France", "expected": "Paris", "tags": ["geography"]}
```

- `expected` is required. Its type depends on the grader.
- `id` is optional: a string or an integer. The default is the case's number among the cases read (1, 2, 3, ...), so
  blank lines do not count. Ids are unique. They appear in grading errors and in the seed mapping, so keep them stable
  when you edit the file.
- `tags` is an optional list of strings.
- Every other key is an input field for the prompt. Names are letters, digits and underscores, and do not start with a
  digit.

## Graders

The six built-in graders below are deterministic and run inside MAEF's own process: no network, no container, and none
of your code. Three more graders (`python`, `command`, `judge`) are described under [Code graders and a judge](#code-graders-and-a-judge).

| `type` | Passes when | Options |
|---|---|---|
| `exact` | The answer equals `expected` after normalising both. | `normalize`: a list of `case`, `whitespace`, `punctuation`. Default `[whitespace]` (trim and collapse runs of whitespace). |
| `contains` | `expected` appears in the answer. | `ignore_case`: true or false (default false). |
| `regex` | The pattern matches the answer. `{expected}` in the pattern is replaced by the escaped expected value. | `pattern` (required, at most 200 characters), `flags` (`ignorecase`, `multiline`, `dotall`), `mode` (`search`, the default, or `fullmatch`). |
| `number` | The answer is within tolerance of `expected`. | `abs_tol`, `rel_tol` (both default 0; the larger allowance applies), `extract`: `whole` (default; the whole answer must be a number, commas allowed) or `last_number` (the last number in the text). |
| `choice` | The letter A-Z the answer picks equals `expected`. | None. It reads `B`, `(b)`, `B.`, `Answer: B`, `the answer is B`, or the last line starting `B)`, `B.` or `B:`. |
| `json_fields` | Every listed field of the answer's JSON equals the same field of `expected` (an object). | `fields`: names, with dots for nesting (`address.city`). A ```` ```json ```` fence or text around the object is tolerated. |

Answers are cut to 20,000 characters before any pattern runs, and a `regex` with a repeated group inside a repeat (such as
`(a+)+`) is refused, so a hostile pattern or answer cannot hang the grader.

A grading result has the same shape as the container graders': `passed`, `failed`, `total` and a short list of `errors`
(case, expected, got). So `hidden_pass_rate`, the report and the statistics work unchanged: the metric is
`passed / total` over the cases the run answered. At most 20 errors are listed.

### Code graders and a judge

| `type` | Passes when | Options |
|---|---|---|
| `python` | Your `grade(output, case)` returns `{"passed": true}`. | `file` (required, in the suite folder), `function` (default `grade`), `timeout_s` (per case, default 10, at most 600). |
| `command` | The command exits 0 in a copy of the agent's workspace. | `run` (required, for example `python -m unittest`), `timeout_s` (required). One case per run: `cases_per_run` must be 1. |
| `judge` | A model's JSON verdict says `passed`. | `profile` (a model profile id, required), `rubric` (a file in the suite folder, required), `repeats` (default 1, at most 9). |

`expected` may be left out of `cases.jsonl` for these three graders.

**`python`.** `grade.py` lives in the suite folder (no path may leave it, and no link may be on the way). It receives
`(output: str, case: dict)`: the answer and the case's fields plus `id`, `expected` and `tags`. It returns a dict with
`passed` (a bool), and optionally `score` (0 to 1) and `note`. The file is only parsed at load time, to check that the
function exists. It is never imported in MAEF's API, worker or CLI process: it runs in the same hardened container the
bowling grader uses (no network, read-only, all capabilities dropped, non-root, 256 MB, a time limit per case). Only the
grader source, the cases and the agent's `output.md` go in; one JSON line comes out. An exception, a timeout or a return
value of the wrong shape is a *grading error* for that case: it is listed in `errors` with an `error` text, counted in
`grading_errors`, and counts neither as passed nor as failed. If every case errors the run has no `hidden_pass_rate`
(not applicable), and the run's ending is unchanged: a grading error is never an agent ending. The mean `score` is
reported as the `grader_score` metric.

**`command`.** The command runs with `sh -c` in the same container, in a writable scratch copy of the files the agent
left in its workspace (the agent's files only: its `output.md` is not copied). There is no network. The image is MAEF's
pinned Python 3.12 image: it has the standard library and `unittest`, but not `pytest`, so write `python -m unittest` or
a script. Exit 0 passes, any other exit fails, and a command that outlives `timeout_s` is killed and fails. If the
runtime cannot start the command (exit 125, 126 or 127), that is a grading error.

**`judge`.** MAEF asks the model of `profile` (a profile in `model-profiles/`) to grade each answer against your
rubric, and wants one JSON object back: `{"passed": true, "score": 0.8, "reason": "..."}`. The prompt is the rubric, the
case and the answer. A reply that is not such an object is a grading error for that case. The call goes through the same
model adapters as runs, from the process that grades (the `maef experiment run` CLI); the key is read from the
environment variable the profile names, only when a project profile references it, and is never given to a container.
With `repeats: N` the judge is asked N times: the case passes on a strict majority, and the `judge_agreement` metric is the
average share of repeats that agreed with the majority, a direct measure of judge noise.

**Judging costs money and is noisy.** Every answered case is a model call (times `repeats`); the same answer can be judged
differently on another day. `maef task lint` and `maef lint` warn about it, `maef experiment run` includes the judge's
calls in its cost estimate (an upper bound), and the judge's tokens and dollars are recorded apart from the agent's:
`judge_tokens_total` and `judge_cost_usd`, while `tokens_total` and `cost_usd` stay the agent's. Prefer a code grader where
an answer can be checked exactly.

**Pinning.** The grader file and the rubric are part of the suite digest, and a judge adds `conditions.task.judge`
(`profile_id`, `profile_digest`, `rubric_digest`, `repeats`) to the run manifest, so a changed judge or rubric is a
different manifest.

## What the agent must output

The agent's answer is the run's `output.md`, which is the model's final reply. With one case per run the whole reply is
the answer, so the task text tells the agent to reply with the answer itself (plus your `answer_format`). With
`cases_per_run: N` the task lists the questions as `Q1` to `QN` and asks for one line per question:

```text
Q1: Paris
Q2: Tokyo
```

An answer may continue on the lines below its `Qk:` line. A missing question scores as failed.

## How seeds map to cases

A run is one seed. The mapping is fixed by the files, so the same seed picks the same case every time:

1. The cases are put in a fixed order by sorting on `sha256("<suite id>:<case id>")`. It looks shuffled, and it does not
   change when you append cases (only the new cases find their place).
2. Seed `s` takes the `cases_per_run` (N) consecutive cases starting at position `s * N`, wrapping around at the end.
   With N = 1 that is case `order[s mod n]`.

Editing a case's text or `expected` changes the suite digest (below) but not the mapping. Adding, removing or renaming
ids changes the mapping, so treat such an edit as a new suite version.

`split_of("<suite id>:<seed>")` is the family-wide rule that assigns dev, validation and test: it works on the seed, not
the case, and is unchanged. See [Statistics](STATISTICS.md) for splits.

### Running every case: `seeds: all`

```yaml
task:
  family: capitals
  noise_levels: [0]
  seeds: all          # or: seeds: {all: true}
```

`all` expands to seeds `0 .. ceil(n / N) - 1`: one seed per case when N is 1, so each case runs once per arm and
repeat. If n is not a multiple of N the last run wraps to the first cases. `all` needs a task suite: a built-in family has
no case count, so it gives no seeds. With a `split:` the seeds of that range are filtered by the same hash rule as any list of seeds: the run covers
the cases whose seed falls in the chosen split, not every case.

## cases_per_run

A run with one case passes or fails: its pass rate is 0 or 1, which is a noisy measurement. Set `cases_per_run: N` to ask
N questions per run (the demo asks six). The run's pass rate is then the share of the N answers that are right, and an
experiment of a few dozen runs becomes statistically usable. N may not exceed the number of cases.

## Pinning

The suite's content digest (the components tree digest over `task.yaml` and `cases.jsonl`) is recorded in every
experiment run's manifest as `conditions.task` (`suite`, `digest`, `cases`, `cases_per_run`). The section is absent for
built-in families, so their manifest digests are unchanged. Two runs with the same manifest digest saw the same suite.
`maef.lock` models agents and components, not tasks, so the lock does not cover suites; the manifest is where the digest
is kept. The server reads the suite from its own project folder when the run is admitted.

## Limits

| Limit | Value |
|---|---|
| `cases.jsonl` size | 10 MiB |
| Cases per suite | 100,000 |
| `task.yaml` size | 64 KiB |
| `cases_per_run` | 100 |
| Answer length graded | 20,000 characters |
| `regex` pattern length | 200 characters |
| `prompt` length | 20,000 characters |
| `description` length | 2,000 characters |
| `noise` templates | 10 |
| Errors listed per grading | 20 |
| `grade.py` size | 256 KiB |
| `rubric` size | 64 KiB |

Suites are read as data: `yaml.safe_load` for the YAML, JSON for the cases, no imports and no code from the files
(`grade.py` is only parsed, and runs in the container). The
folder and both files must be regular files inside the project's `tasks/` (links are refused), and the id is only ever used
as a folder name after it matches `^[a-z0-9]+(-[a-z0-9]+)*$`.

## `maef lint`

`maef lint` checks every folder under `tasks/`: a missing or unknown key, bad grader options, a placeholder with no
matching field, a `{expected}` in the prompt, an empty or oversized cases file, an `expected` of the wrong type for the
grader, duplicate ids, and a bad JSON line (reported as `tasks/<id>/cases.jsonl: line 7: not valid JSON ...`). A suite
whose id equals a built-in family (`bowling`, `settings`, `demo`) is refused, and an experiment that names it says so.

## Where this fits

`maef bench run` still takes only the built-in families; suites run through experiments (`maef experiment run`). To see how
an experiment is planned and read, see [Concepts](CONCEPTS.md) and [Statistics](STATISTICS.md). To compare arms on your suite, make
the task with `maef task new`, then run `maef experiment new --task <id>` to write the experiment.
