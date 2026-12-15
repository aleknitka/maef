# Skill on vs skill off (ablation)

**Question:** an agent has a skill. Does it actually help?

**Setup:** none - `tdd-engineer` ships with `skills/python-sandbox.md`, and the second arm removes it
with an `overrides` overlay (`skills: {remove: [...]}`). You only need a model profile:

```bash
cp examples/model-profiles/ollama.yaml model-profiles/    # or lmstudio / openrouter
```

**Command:**

```bash
maef experiment validate examples/skill-ablation/spec.yaml
maef experiment run examples/skill-ablation/spec.yaml --yes
maef experiment report <id>
```

**Expected shape:** 10 planned runs, and a report with two arm columns plus a comparison
`without-skill vs with-skill` per metric.

**How to read it:** `without-skill` is the changed arm (it removed something), so a `worse` verdict
on `hidden_pass_rate` means the skill was doing its job. `within noise` means the skill made no
measurable difference at this size; raise seeds and repeats before you believe that.

**Cost:** 10 runs on `bowling`; $0 with a local model, and `maef experiment plan` prints the estimate
for a hosted one.
