# Quickstart: your first experiment

From a clone to an experiment you wrote yourself, without a cloud account. The first step needs no model at all.
Inside the checkout every command is written `uv run maef ...` (or activate `.venv` once and drop the `uv run`).

## 1. See it work

```bash
uv sync
uv run maef demo
```

The demo runs a real two-arm experiment on a built-in fake model - about 15 seconds, no key, no network, nothing
installed or left behind - and prints a report: one agent with and without an extra skill, over 5 seeds at 3
difficulty levels, each run twice. `--keep DIR` keeps the demo project to look around in.

## 2. Point at a model

```bash
uv run maef init --backend ollama
```

This writes `model-profiles/local-default.yaml`, an `artifacts/` folder and `runs/maef.db`. Use
`--backend lmstudio` for LM Studio, and pull one tool-calling model first (`ollama pull qwen3:8b`). No local
server? `--backend openrouter` uses a free hosted model: export `OPENROUTER_API_KEY` first, and remember that
prompts then leave your machine.

Now give MAEF access keys and start the API and the worker, in two terminals:

```bash
export MAEF_API_TOKEN=$(uv run maef admin token create --name me --scopes read,runs:write,experiments:write)
export MAEF_WORKER_CREDENTIAL=$(uv run maef admin worker create --id worker-1)
```

```bash
MAEF_EXECUTION_ENABLED=1 MAEF_ALLOW_DIRTY=1 uv run maef api   # terminal 1
uv run maef worker                                           # terminal 2, same exports
```

`maef init` needs `git`: agent definitions are pinned by a git revision.

## 3. Write your first experiment

An experiment compares *arms* of an agent on the same tasks. Save this as `hello-ab.yaml` (the same file is in
`experiments/examples/hello-ab.yaml`):

```yaml
schema_version: maef.dev/v1alpha1
id: hello-ab
question: Does the python-sandbox skill help the TDD engineer?
arms:
  with-skill: {agent: tdd-engineer}
  without-skill: {agent: tdd-engineer@no-python-skill}
task: {family: bowling, noise_levels: [0], seeds: [5]}
split: dev
repeats: 1
metrics: [hidden_pass_rate, tokens_total]
budget_per_run: {max_tokens: 300000, max_turns: 30}
```

Check it for free, then run it (two runs, a first taste, not a verdict):

```bash
uv run maef experiment validate hello-ab.yaml
uv run maef experiment plan hello-ab.yaml
uv run maef experiment run hello-ab.yaml --yes
uv run maef experiment status <id>
uv run maef experiment report <id>
```

`plan` prints one line per run (`arm seed noise repeat split`) and costs nothing. `run` prints the experiment id,
and `report` prints the Markdown report.

## 4. Read the report

- A metric label carries a version: `hidden_pass_rate@2` is version 2 of `hidden_pass_rate`. Two reports with the
  same `@N` mean the same thing by the same definition ([STATISTICS.md](STATISTICS.md) has each definition).
- Each arm cell is a mean with a 95% interval and the spread: `0.85 [0.81, 0.89], sd 0.16`.
- A comparison is one arm against the baseline: `+0.41 (95% CI +0.32 to +0.49)` is the mean difference and its
  interval.
- The verdict is `better` or `worse` only when the interval excludes 0 and the permutation test agrees;
  `within noise` otherwise; `insufficient data` when there are fewer than 2 paired instances.
- Trust a verdict when the number of instances is large enough and the interval is far from 0. With one seed and
  one repeat you will usually see `insufficient data` - MAEF refusing to call a winner on too little data. Grow
  `seeds` and `repeats` when you want an answer.

## 5. Ask your own question

`maef experiment new` writes the spec for you. Name the agent, the question, the task and the size with flags:

```text
uv run maef experiment new --agent hello --question skill --skill NAME --task capitals --size smoke
```

`NAME` is the skill to test. The command writes `experiments/<name>.yaml` and checks it.

Run it with no flags in a terminal and it asks each question in turn. Before it runs anything, it shows the run
count, the cost estimate and the lint result, then asks for confirmation. Pass `--yes` to run without asking, or
`--no-run` to write the spec only.

To test on your own problem, see [Bring your own task](TASKS.md).

Next: [CONCEPTS.md](CONCEPTS.md) for the words, [MANUAL.md](MANUAL.md) for everything else.
