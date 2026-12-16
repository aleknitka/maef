# Importing Inspect AI tasks

Status: design (S1.1, maef#595). Inspect AI (UK AI Safety Institute, MIT) is a Python evaluation framework with
thousands of ready tasks (`inspect_evals`). Mapping one of its tasks to a MAEF task family gives MAEF real,
non-saturated benchmarks without writing them again. This note settles the mapping, the pins and what is refused;
the build follows. Code: `apps/api/maef_api/bench/suites.py` (the suite format), `apps/api/maef_api/task_cli.py`
(`maef task`).

## What Inspect gives, and what MAEF needs

An Inspect `Task` is a `dataset` (a list of `Sample`s: `input`, `target`, `id`, `metadata`, `files`, `sandbox`), a
`solver` (a chain that turns a sample into model calls, possibly with tools), a `scorer` (turns the transcript into
a `Score`) and an optional `sandbox` (a Docker environment). MAEF wants `tasks/<id>/task.yaml` (prompt template,
answer format, grader) and `cases.jsonl` (one line per case: the template fields plus `expected`), run in a sandbox
profile.

| Inspect | MAEF | Notes |
|---|---|---|
| `dataset` samples | `cases.jsonl` | `id` kept; `input` split into the prompt fields; `target` becomes `expected`; `metadata` kept as `tags`/metadata |
| `task.yaml` prompt | `prompt` template | `{field}` placeholders from the case |
| `scorer` (exact/match/include) | built-in grader (`exact`, `includes`, ...) | the default |
| `scorer` (model_graded_*) | judge grader | the judge model is pinned in the profile; its budget comes from the run |
| `scorer` (python/custom) | python grader in the sandbox | the scorer's code is kept as a grader file and run under the sandbox profile |
| `sandbox` (Docker) | a sandbox profile | image, network, limits; the image must be pinned by digest |
| `epochs` | `repeats` in the experiment | the experiment controls repeats, not the suite |
| `solver` = `generate()` (single turn) | supported | the normal case |
| `solver` = agent/tool chains, multi-turn | **refused** | MAEF's loop owns the agent; importing a solver would hide it |
| `Sample.files`, `Sample.sandbox` | written into the case, read by the sandbox | listed when not representable |

## Pinned, not floating

The import records its inputs in the suite itself, so a case set can be reproduced: a `source:` block in
`task.yaml` with `kind: inspect`, the task name, the `inspect_ai` version, the `inspect_evals` version (or the local
path), and the dataset revision (a git sha or a hub revision) when the task reads one. The run manifest already
covers the suite by digest, so a run names the exact cases it used; the `source:` block names where they came from.

## Command

```
maef task import --inspect <task> [--limit N] [--epochs N] [--sandbox PROFILE] [--out DIR]
```

`<task>` is an Inspect task reference (`inspect_evals/hellaswag`) or a local `.py` file that builds one. It writes
`tasks/<id>/task.yaml` and `cases.jsonl`, prints the mapping it chose (dataset size, scorer → grader, sandbox →
profile) and every part it did not represent, one line each - nothing is dropped silently. `--limit` keeps the
first N cases (for a first run); the default is every case. The import never downloads the model and never calls a
model: only the dataset is fetched (and it is cached by Inspect).

## Dependencies

`inspect_ai` and `inspect_evals` are large dependency trees. They go in an **optional extra** (`inspect`), not the
core: `uv sync --extra inspect`. The importer imports them lazily and says exactly that when they are missing.

## Build plan

1. `apps/api/maef_api/inspect_import.py`: load a task (lazy import), map samples, pick the grader, list what is not
   represented, write the suite.
2. `maef task import --inspect` in `task_cli.py` (the CSV/JSONL path stays).
3. `source:` in the suite model (`suites.py`) and in the suite digest? No - the digest covers the cases and the
   task; `source` is metadata. Print it in `maef task lint`/`preview`.
4. Tests: a tiny in-memory Inspect task built in the test (no download): samples → cases, exact scorer → exact
   grader, an unsupported solver refused, `--limit`, and a sandbox mapping; `source:` recorded.
5. Docs: a section in COMPONENTS.md (or a task-suites page) and the CHANGELOG entry.

## Open questions

1. **Dataset revision.** Inspect datasets come from Hugging Face; the revision is taken from the loaded dataset
   when available, else recorded as `unknown` and the import warns. Recommended: refuse `--pin` when unknown.
2. **Where the imported task lives.** Recommended: `tasks/<id>/` in the project, committed, like any suite.
3. **Epochs.** Recommended: import one case per sample; repeats belong to the experiment.
