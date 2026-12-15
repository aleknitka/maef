# Model A vs model B, at fixed settings

**Question:** the same agent and settings on two models (or two servers) - which does better?

**Setup:** a model profile is found by its FILE name, which must equal its `id`. The shipped examples
carry their ids inside, so copy them under that name:

```bash
cp examples/model-profiles/ollama.yaml model-profiles/ollama-qwen3-8b.yaml
cp examples/model-profiles/lmstudio.yaml model-profiles/lmstudio-qwen3-8b.yaml
```

(Any two profiles work: edit `base_url` and `model_id` in a copy of `local-default.yaml`.)

**Command:**

```bash
maef experiment validate examples/model-ab/spec.yaml
maef experiment run examples/model-ab/spec.yaml --yes
maef experiment report <id>
```

**Expected shape:** 10 planned runs; the report compares `via-lmstudio` against `via-ollama` per
metric, and the model profile is NOT in `fixed:` (it is the thing under test).

**How to read it:** a model difference is usually the largest effect you will see, but it is still
a comparison against noise: `better` with a tight interval is a real difference; `within noise`
means these two models are indistinguishable on this task at this size.

**Cost:** 10 runs; the local servers are free, and `maef experiment plan` prices hosted profiles.
