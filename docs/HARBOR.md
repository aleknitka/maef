# Importing Harbor / Terminal-Bench tasks

Status: design, for review (S1.1b, maef#602). Harbor (Apache-2.0, `harbor` 0.28.0) runs third-party agent CLIs
inside task containers; its tasks are Terminal-Bench-style terminal tasks. The plan "MAEF: where next" says to
integrate task sources rather than compete with them, so this note maps a Harbor task onto a MAEF task family the
way S1.1 did for Inspect AI ([INSPECT.md](INSPECT.md)). One thing does not fit yet and needs a decision before the
build.

## What a Harbor task is

`harbor.models.task.task.Task` loads a folder:

```text
task_dir/
  instruction.md        the prompt the agent reads
  task.toml             TaskConfig: verifier, agent, environment, solution, steps, artifacts
  environment/          Dockerfile or docker-compose.yaml (the agent's container)
  solution/solve.sh     the oracle solution (graded by the tests)
  tests/test.sh         the verifier: runs inside the task container, after the agent
```

The verifier is a shell script (plus whatever files it references) run in the task's own environment against the
files the agent left. That is exactly MAEF's `command` grader shape: a shell command over the agent's workspace in
a pinned image.

## The mapping

| Harbor | MAEF | Notes |
|---|---|---|
| `instruction.md` | `prompt` and one case | the instruction is the whole case; it is stripped of canary lines as Harbor does |
| `tests/test.sh` and its files | `command` grader | `run: bash /tests/test.sh`, the test tree shipped to the container (below) |
| `environment/` image | `grader.image` and a sandbox profile | the tests need the task's own tools; the image must be pinned by digest |
| `task.toml` `verifier.timeout_sec` | `grader.timeout_s` | capped at MAEF's 600 s |
| `solution/solve.sh` | **not imported** | it is the oracle; MAEF runs your agent |
| `task.toml` `agent`, `metadata`, `artifacts`, `steps` | listed as not represented | an agent config describes the tested agent; MAEF supplies its own. Multi-step tasks are refused |
| the source of the task | `source:` block | `kind: harbor`, the task name, the harbor version, the image reference and digest |

One task is one case: the command grader already runs against one run's workspace (`cases_per_run` must be 1),
and a terminal task is not a question with many instances.

## The decision: how the test tree reaches the grading container

The `command` grader today runs only the `run` string; the suite can ship `grade.py` and `rubric.md`, but not a
folder of test files next to a shell script. Harbor tests routinely reference sibling files (`tests/run_tests.py`,
fixtures, expected outputs), so inlining `test.sh` would break them.

Options:

1. **`grader.files` (recommended).** A list of files or folders inside the suite folder, read like `grade.py`
   (`read_suite_file`: no links, no `..`, size-capped), copied read-only into the grading container at a fixed
   path (`/tests/`), with the agent's workspace at the working directory. `run` then sees them. This is a small,
   general extension that also serves any hand-written command grader, and it keeps the files lintable and
   reviewable in the suite.
2. **Inline the test script.** `run` contains the whole `test.sh`. Fragile for multi-file tests and unreadable in
   `task.yaml`.
3. **A python grader that unpacks an embedded archive.** Works today with no format change, but hides the tests
   in a blob: `lint` cannot read them, the digest is opaque, and a reviewer cannot see what grades.

Recommended: option 1, with the files part of the suite digest (as grader files already are).

## Where tasks come from

Harbor fetches datasets (its `hub`/`download` commands). MAEF never fetches: `maef task import --harbor DIR` takes
a local task folder (or a folder of task folders), the same rule as the CSV and Inspect imports. Fetching stays
Harbor's job, outside the import.

## Refusals

- A task with `steps` (multi-step) is refused: MAEF runs one agent loop per run.
- A task whose tests need a service from `docker-compose` (a database, a server) is refused unless the grader can
  run it alone; the note names the service.
- An environment image not pinned by digest is refused (as everywhere in MAEF), with the message saying how to pin
  it: build the Dockerfile once, push it, and pass the digest.

## Build plan

1. `apps/api/maef_api/harbor_import.py`: load a task folder (`harbor` extra, lazy), map it, list what is not
   represented.
2. `grader.files` in the suite model, `code_graders` (copy into the container) and the digest; docs in TASKS.md.
3. `maef task import --harbor DIR [--id NAME] [--force]` in `task_cli.py`.
4. Tests: a small task folder built in the test (instruction, task.toml, tests/test.sh with a sibling file, a
   Dockerfile), the mapping, the multi-step refusal, the unpinned-image refusal, and the grader running the
   shipped files in the container test if one is already available.
5. Docs: the TASKS.md section and the CHANGELOG entry.

## Open questions for review

1. Is `grader.files` acceptable scope (a suite-format change), or should the Harbor import be limited to tasks
   whose test is a single self-contained script until then?
2. The environment image is usually a Dockerfile, not a digest. Refuse until the user builds and pins it
   (recommended), or import with the Dockerfile recorded and a warning?
3. Terminal-Bench tasks are long and expensive (many tool calls per run). Import them as they are, or add a
   `--max-turns` default to the generated experiment notes?
