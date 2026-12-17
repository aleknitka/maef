# Bring your own task

**Question:** does this change help on *my* problem, not on a built-in benchmark?

**Setup:** a task suite is a folder under `tasks/`: `task.yaml` (the prompt template and the rules)
and `cases.jsonl` (one case per line: the fields the prompt fills in, and the expected answer or the
check). The example suite is [`examples/tasks/capitals`](tasks/capitals):

```bash
cp -r examples/tasks/capitals tasks/
cp examples/model-profiles/ollama.yaml model-profiles/ollama-qwen3-8b.yaml
maef task preview capitals          # what the agent will be asked, and checked against
```

If you already have the cases, `maef task import` writes the suite for you: a CSV or JSONL table
(`maef task import capitals data.csv --input question --expected answer`) or an Inspect AI task
(`maef task import --inspect inspect_evals/hellaswag --limit 50`, with `uv sync --extra inspect`).
See [docs/TASKS.md](../../docs/TASKS.md#import-an-existing-dataset).

**Command:**

```bash
maef experiment validate examples/own-task/spec.yaml
maef experiment run examples/own-task/spec.yaml --yes
maef experiment report <id>
```

**Expected shape:** 10 planned runs on your suite (the plan names `capitals` as the family), and a
report with the same metrics as any built-in family.

**How to read it:** everything in the earlier examples applies; what changes is the meaning of
`hidden_pass_rate` - it is the share of your cases the agent got right, by your check. Keep the
suite small while you iterate and grow it when a verdict looks close.

**Cost:** 10 runs; $0 with a local model, and `maef experiment plan` prices a hosted one.
