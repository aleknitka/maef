# A runtime setting: temperature 0 vs 0.7

**Question:** does a model setting change the result, or only the style?

**Setup:** none beyond a model profile (`cp examples/model-profiles/ollama.yaml model-profiles/`). Both
arms are the same agent; the arms differ only in `overrides.runtime.model.temperature`, and `fixed:`
lists `runtime_settings` so the spec is refused if anything else differs.

**Command:**

```bash
maef experiment validate examples/setting-ab/spec.yaml
maef experiment run examples/setting-ab/spec.yaml --yes
maef experiment report <id>
```

**Expected shape:** 10 planned runs; the report compares `temperature-0-7` against `temperature-0`
per metric.

**How to read it:** a setting often changes `tokens_total` clearly while `hidden_pass_rate` stays
`within noise` - that is a real answer too (the setting costs more without helping). Trust only
`better`/`worse` verdicts with a decent number of instances.

**Cost:** 10 runs; $0 locally, and `maef experiment plan` prices a hosted profile.
