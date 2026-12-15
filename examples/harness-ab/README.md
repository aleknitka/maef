# Harness comparison

**Question:** does the same agent do better under MAEF's own loop or under another agent framework?

**Setup:** this example needs Podman (or Docker) and the harness images. See
[docs/HARNESSES.md](../docs/HARNESSES.md) for what each harness is and how the images are built.
`maef harness list` shows what is available on your machine.

```bash
cp examples/model-profiles/ollama.yaml model-profiles/ollama-qwen3-8b.yaml
```

**Command:**

```bash
maef experiment validate examples/harness-ab/spec.yaml
maef experiment run examples/harness-ab/spec.yaml --yes
maef experiment report <id>
```

**Expected shape:** 10 planned runs; each arm runs the same agent through a different loop, and the
report compares `deepagents` against `maef` per metric. `harness` is not in `fixed:`.

**How to read it:** a harness changes many things at once (how tools are exposed, how turns are
counted), so read it as "this setup, in this loop", not as a judgement of the framework. Check
`tokens_total` and `turns` beside `hidden_pass_rate`: a "better" score at twice the tokens is a
different trade.

**Cost:** 10 runs plus container starts; local models are free, and `maef experiment plan` prices a
hosted profile.
