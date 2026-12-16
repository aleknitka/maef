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

   `--grader` is one of `exact`, `contains`, `regex`, `number`, `choice`, `json_fields`, or the code graders `python`,
   `command` and `judge`. The code graders also write `grade.py` (python) or `rubric.md` (judge); the command
   scaffold is a small coding task with its test inside `task.yaml`. For `judge`, `grader.profile` is set to your first
   model profile in `model-profiles/`, or to the placeholder `set-your-profile` when there is none. In that case set it
   yourself: `maef task lint` fails until you do. The command prints that, and warns that judging costs money and is noisy.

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
| `maef task new ID` | Writes `tasks/ID/task.yaml` and `cases.jsonl` with a starting template, plus `grade.py` or `rubric.md` for `python` and `judge`. | `--grader` (`exact`, `contains`, `regex`, `number`, `choice`, `json_fields`, `python`, `command`, `judge`), `--dir` |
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
- `--grader` takes `exact`, `contains`, `number`, `choice`, `python` or `judge`. `python` and `judge` also write a starting `grade.py` or `rubric.md` (an existing one is kept); for `judge` see the profile note under [Start in one minute](#start-in-one-minute). `command` is refused: its test checks the files an agent writes, which a table of cases cannot supply, so use `maef task new ID --grader command`. `regex` and `json_fields` need a hand-written `task.yaml`.
- An existing suite folder is not overwritten unless you pass `--force`. `--force` replaces the two files only.
- The command runs lint on the new suite and reports its problems.

### Import an Inspect AI task

[Inspect AI](https://inspect.aisi.org.uk/) is another evaluation framework, and `inspect_evals` has thousands of
ready tasks. With the optional `inspect` extra installed (`uv sync --extra inspect`), MAEF can turn one into a
suite:

```bash
maef task import --inspect inspect_evals/hellaswag --limit 50
```

- The dataset becomes the cases: a sample's input is the question, its target the expected answer, and scalar
  metadata becomes tags.
- The scorer becomes the grader: `exact`, `match`, `includes`, `choice`, `pattern` and the `answer` scorers are
  mapped to a built-in grader, and `model_graded_qa`/`model_graded_fact` to a `judge` (which needs a model
  profile). A scorer MAEF has no equivalent for is refused with its name, not guessed.
- Multiple-choice samples get their options in the prompt, formatted `A) ...` as Inspect does.
- The solver must be a plain generation loop (`generate()`). An agentic or tool-using solver is refused: MAEF's
  own loop runs the agent, so importing it would hide the agent.
- `--limit N` keeps the first N cases; `--first-target` keeps the first answer when a case accepts several;
  `--sandbox PROFILE` records a sandbox profile in `source:`; `--force` overwrites an existing folder.
- The suite records where it came from in `source:` (the task, the Inspect versions, a dataset revision when one
  is known), and the command prints every part it could not represent - nothing is dropped silently.

The import downloads the dataset (Inspect caches it) but never a model, and never calls one.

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
| `source` | no | Where the cases came from (written by `maef task import --inspect`): a mapping such as `kind: inspect`, the task, the versions. Informational; it is shown by `maef task lint` and `maef task preview`. |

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

Every task has one grader. It checks each answer against the case's `expected` value, or against a rule you write.
The run reports `hidden_pass_rate`: the share of cases that pass.

### Which grader?

Pick the cheapest grader that can check the answer.

- **Built-in** (`exact`, `contains`, `regex`, `number`, `choice`, `json_fields`). Use these when a rule can check the
  answer. They are free, fast and deterministic: the same answer always gets the same verdict. Most factual, numeric
  and multiple-choice tasks fit here.
- **`python`**. Use this when a rule is not enough, but you can write the check in code. For example, accept several
  spellings, or compute a value from the answer. It runs in an isolated container.
- **`command`**. Use this for coding tasks. The agent writes files, and a shell command decides pass or fail.
- **`judge`**. Use this for open-ended answers that no rule or code can check. It costs money and is noisy. Read
  [Model as judge: costs and biases](#model-as-judge-costs-and-biases) before you use it.

If you can write the check as a rule, use a built-in grader. Use `judge` last.

### Built-in graders

The six built-in graders are deterministic. They run inside MAEF's own process: no network, no container, and no code
of yours. The three code graders (`python`, `command`, `judge`) are described under
[Code graders and a judge](#code-graders-and-a-judge).

| `type` | Passes when | Options |
|---|---|---|
| `exact` | The answer equals `expected` after normalising both. | `normalize`: a list of `case`, `whitespace`, `punctuation`. Default `[whitespace]` (trim and collapse runs of whitespace). |
| `contains` | `expected` appears in the answer. | `ignore_case`: true or false (default false). |
| `regex` | The pattern matches the answer. `{expected}` in the pattern is replaced by the escaped expected value. | `pattern` (required, at most 200 characters), `flags` (`ignorecase`, `multiline`, `dotall`), `mode` (`search`, the default, or `fullmatch`). |
| `number` | The answer is within tolerance of `expected`. | `abs_tol`, `rel_tol` (both default 0; the larger allowance applies), `extract`: `whole` (default; the whole answer must be a number, commas allowed) or `last_number` (the last number in the text). |
| `choice` | The letter A-Z the answer picks equals `expected`. | None. It reads `B`, `(b)`, `B.`, `Answer: B`, `the answer is B`, or the last line starting `B)`, `B.` or `B:`. |
| `json_fields` | Every listed field of the answer's JSON equals the same field of `expected` (an object). | `fields`: names, with dots for nesting (`address.city`). A ```` ```json ```` fence or text around the object is tolerated. |

Answers are cut to 20,000 characters before any pattern runs. A `regex` with a repeated group inside a repeat (such as
`(a+)+`) is refused, so a hostile pattern or answer cannot hang the grader.

A grading result has the same shape as the container graders': `passed`, `failed`, `total` and a short list of `errors`
(case, expected, got). So `hidden_pass_rate`, the report and the statistics work unchanged: the metric is
`passed / total` over the cases the run answered. At most 20 errors are listed.

### Code graders and a judge

| `type` | Passes when | Options |
|---|---|---|
| `python` | Your `grade(output, case)` returns `{"passed": true}`. | `file` (required, in the suite folder), `function` (default `grade`), `timeout_s` (per case, default 10, at most 600), `image` (see [Custom grading image](#custom-grading-image)). |
| `command` | The command exits 0 in a copy of the agent's workspace. | `run` (required, for example `python -m unittest`), `timeout_s` (required), `image` (optional). One case per run: `cases_per_run` must be 1. |
| `judge` | A model's JSON verdict says `passed`. | `profile` (a model profile id, required), `rubric` (a file in the suite folder, required), `repeats` (default 1, at most 9). |

`expected` may be left out of `cases.jsonl` for these three graders.

**`python`.** The grader file lives in the suite folder. MAEF calls `grade(output, case)` with the agent's answer as a
string, and the case's fields plus `id`, `expected` and `tags`. Return a dict with `passed` (a bool). `score` (0 to 1)
and `note` are optional. The grader runs in an isolated container: no network, a read-only file system, no Linux
capabilities, a non-root user, 256 MB of memory, and a time limit per case. MAEF never imports your file in its own
process. It only checks at load time that the function exists.

```yaml
grader:
  type: python
  file: grade.py
  timeout_s: 10
```

```python
def grade(output: str, case: dict) -> dict:
    needed = case["expected"].split()
    found = [w for w in needed if w.lower() in output.lower()]
    passed = len(found) == len(needed)
    return {"passed": passed, "score": len(found) / len(needed), "note": f"found {len(found)} of {len(needed)}"}
```

An exception, a timeout or a wrong return value is a grading error for that case. It is listed in `errors` with an
`error` text and counted in `grading_errors`. It counts neither as passed nor as failed. If every case errors, the run
has no `hidden_pass_rate`. A grading error is never counted as an agent failure. The mean `score` is reported as the
`grader_score` metric.

**`command`.** For coding tasks. The command runs with `sh -c` in the same kind of container, in a scratch copy of the
files the agent left in its workspace. Only those files are copied. Your suite folder is not copied, so the command
must check what the agent wrote. It cannot read a test file you keep next to `task.yaml`. The image is Python 3.12 with
the standard library and `unittest`. It has no `pytest`, so use `python -m unittest` with the default image, or a
[custom image](#custom-grading-image) that has `pytest`. Exit 0 passes. Any
other exit fails, and a command that runs past `timeout_s` is killed and fails. Exit codes 125, 126 and 127 mean the
runtime could not start the command. That is a grading error, not a failed case.

The agent controls every file in that copy, so do not let them decide how the test runs. Write the test outside the
workspace (for example `/tmp/maef-test/`), run it with `python -I`, and add the workspace to `sys.path` only after the
standard library is imported. Otherwise a file the agent leaves behind, such as `unittest.py` or `conftest.py`, can
replace the test machinery and fake a pass. `maef task new --grader command` writes a test that does this.

```yaml
cases_per_run: 1
grader:
  type: command
  run: python -c "from solution import add; assert add(2, 3) == 5"
  timeout_s: 30
```

#### Custom grading image

The default image has only the Python standard library. A `python` or `command` grader can name its own image with
`image:` when it needs more, such as `pytest`. For example, a `Containerfile`:

```dockerfile
FROM python:3.12-slim
RUN pip install --no-cache-dir pytest==8.3.4
```

Build it and push it to a registry, then read its digest:

```
docker build -t registry.example/graders/py-pytest -f Containerfile .
docker push registry.example/graders/py-pytest
docker inspect --format '{{index .RepoDigests 0}}' registry.example/graders/py-pytest
```

With podman, use `podman image inspect --format '{{index .RepoDigests 0}}' IMAGE`. Then reference the digest:

```yaml
grader:
  type: command
  run: python -m pytest -q
  timeout_s: 60
  image: registry.example/graders/py-pytest@sha256:<64 hex digits>
```

The image must be pinned by digest, as sandbox profile images are. `maef task lint` refuses a tag, with a fix hint,
unless `MAEF_ALLOW_UNPINNED_IMAGES=1` is set (for a local image). `image` is refused for the other grader types. The
`python` grader runs `python3 -I`, so the image needs `python3` on `PATH`. An image that does not exist or lacks
`python3` is a grading error, not an agent failure.

The security model does not change: the container has no network, a read-only file system, no capabilities, user
65534:65534, and the same memory, process and time limits. The image reference is part of the suite digest and is
recorded in the run manifest (`conditions.task.grader_image`).

**`judge`.** A model reads your rubric, the case and the agent's answer, and returns one JSON object:
`{"passed": true, "score": 0.8, "reason": "..."}`. The model is the one in `profile`, a profile id from
`model-profiles/`. A reply that is not that object is a grading error for that case. With `repeats: N`, a case passes
on a strict majority of the N verdicts. The judge is called by the API server, with the server's credentials (the
model-profile variables the server's project names). `maef experiment run` only asks the server to judge each finished
run, so the machine running it needs no model key. Those keys are never given to a container.

```yaml
grader:
  type: judge
  profile: local-default
  rubric: rubric.md
  repeats: 3
```

A rubric is plain text with pass and fail criteria. For example, `rubric.md`:

```text
Pass only if the answer names the root cause in one sentence and gives one fix that the case's logs support.
Fail if it names a cause that is not in the case, or if it gives more than one fix.
```

#### Model as judge: costs and biases

**Costs.** Each answered case is one model call, times `repeats`. The judge's tokens and cost are recorded apart from
the agent's. They appear as `judge_tokens_total` and `judge_cost_usd`. `tokens_total` and `cost_usd` stay the agent's
numbers. The judge's cost counts toward the experiment's `ceiling_usd`: once the spend reaches the ceiling, the server
refuses to judge more runs (409 `ceiling_reached`) and those runs stay ungraded. `maef experiment run` includes the judge in its cost estimate as an upper bound. `maef task lint` and
`maef lint` warn that a judge costs money.

**Noise.** The same answer can get a different verdict on another day. Set `repeats` to 3 or more for any result you
will report. Read `judge_agreement`. It is the average share of repeats that matched the majority. A low value means
the rubric is vague, or the case is borderline.

**Biases.** A judge model tends to:

- prefer longer answers;
- prefer answers written in the style of its own model family;
- be swayed by the order of options in the case or the rubric;
- accept a confident answer, even when it is wrong.

**Mitigations.**

- Write a rubric with explicit pass and fail criteria. Avoid words like "good" or "clear" without a test for them.
- Use a judge from a different model family than the agent under test.
- Read a sample of the verdicts by hand, both passes and fails. Do this again whenever you change the rubric or the model.
- Prefer a rule grader when one works. A rule does not drift, and it does not need a sample check.

**Pinning.** The grader file and the rubric are part of the suite digest. A judge adds `conditions.task.judge`
(`profile_id`, `profile_digest`, `rubric_digest`, `repeats`) to the run manifest. A changed judge or rubric therefore
gives a different manifest.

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
