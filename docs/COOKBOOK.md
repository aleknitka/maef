# Cookbook: did my change help?

Six worked examples, one per question people actually ask. Each is a folder in `examples/` with a README and a
minimal experiment spec: copy it, point it at a model, run it, read the report. With a local model they cost
nothing.

| Your question | Example | What differs between the arms |
|---|---|---|
| Did my prompt rewrite help? | [prompt-ab](https://github.com/aleknitka/maef/blob/main/examples/prompt-ab/README.md) | the instructions file |
| Does this skill do anything? | [skill-ablation](https://github.com/aleknitka/maef/blob/main/examples/skill-ablation/README.md) | one skill, on or off |
| Which model should I use? | [model-ab](https://github.com/aleknitka/maef/blob/main/examples/model-ab/README.md) | the model profile |
| Does this setting matter? | [setting-ab](https://github.com/aleknitka/maef/blob/main/examples/setting-ab/README.md) | temperature |
| Does another harness do better? | [harness-ab](https://github.com/aleknitka/maef/blob/main/examples/harness-ab/README.md) | the harness |
| Does it help on my own tasks? | [own-task](https://github.com/aleknitka/maef/blob/main/examples/own-task/README.md) | your task suite |

Every example follows the same shape:

1. **Setup** - copy the model profile (and any file the example needs) the README names.
2. **Check** - `maef experiment validate <spec>` and `maef experiment plan <spec>` are free: they show the runs
   and the cost before anything executes.
3. **Run** - `maef experiment run <spec> --yes`, then `maef experiment report <id>`.
4. **Read** - one comparison per metric, `better`/`worse` only when the interval excludes zero and the test
   agrees, `within noise` otherwise, `insufficient data` on too few instances.

The first two things to know about reading any of them: a single seed and repeat is a smoke test, not a verdict
(raise `seeds.count` and `repeats`), and a `within noise` answer is a real answer - it says this experiment could
not tell the difference.

The words (arm, seed, noise, split, repeat, verdict) are in [CONCEPTS.md](CONCEPTS.md); the report's columns are
explained in [STATISTICS.md](STATISTICS.md).
