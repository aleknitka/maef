# Prompt A vs prompt B

**Question:** you rewrote the agent's instructions. Did it help?

**Setup:** this example needs a second instructions file inside the agent folder, because
`overrides.instructions` names a file the agent can read:

```bash
cp examples/prompt-ab/files/SYSTEM-strict.md agents/research-analyst/
cp examples/model-profiles/ollama.yaml model-profiles/    # or lmstudio / openrouter
```

**Command:**

```bash
maef experiment validate examples/prompt-ab/spec.yaml
maef experiment plan examples/prompt-ab/spec.yaml
maef experiment run examples/prompt-ab/spec.yaml --yes
maef experiment report <id>
```

**Expected shape:** a plan of 10 runs (2 arms x 5 seeds x 1 noise x 1 repeat), then a report with one
row per arm and metric, and one comparison line `system-strict vs system on hidden_pass_rate: ...`.

**How to read it:** the comparison is the second arm minus the first (the baseline). `better` means
the interval stays above zero and the test agrees - the prompt change really helped on that metric;
`within noise` means this experiment cannot tell; `insufficient data` means too few paired instances.
One seed and one repeat is a smoke test, not a verdict: raise `seeds.count` and `repeats` for one.

**Cost:** 10 runs on `bowling`. With a local model it is $0; with a hosted one, `maef experiment plan`
prints the dollar estimate from the profile's pricing (and `ceiling_usd` stops the run at a limit).
