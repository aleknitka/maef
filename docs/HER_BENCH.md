# HER-Bench and what MAEF could take from it

Status: design proposal. Nothing in this document is built, except where it says "today".

Written on branch `dev/her-bench` at commit `940b63f`. Claims about MAEF's current behaviour were checked against the
code and docs at that commit. The paper's figures come from a summary written by a research agent. Parts of the
appendices were read only in part, and the figures were not re-checked against arXiv.

## Summary

- HER-Bench asks whether an LLM, working inside its vendor's agent CLI, can write an executor harness for a research
  task from a spec, and then improve that harness over four rounds on a dev set. Each version is also scored on a
  held-out set from different papers. Haolun Li, Peixuan Han and Jiaxuan You, "HER-Bench: Can Agents Build and Evolve
  a Research Agent Harness?", arXiv:2612.09903 (v1). Code: https://github.com/kekekawaii2839/her-bench (not verified).
- The paper's main finding is that every builder's self-selected version beats its starting harness on the held-out
  set. It also finds that building and evolving are separate abilities, and that evolved harnesses cost more and do
  not score higher for it.
- MAEF already has most of the statistics and bookkeeping this kind of study needs: paired comparisons, bootstrap
  intervals, a sign-flip test with Holm correction, run manifests with digests, a harness factor (H.2) and a model
  proxy that measures every harness the same way (H.1). It does not yet have a quality-cost view, a dev/held-out gap
  check, deterministic output gates, cluster-aware aggregation, or a judge.
- Proposed work, in order: (1) quality-cost view, (2) dev/held-out gap flag, (4) deterministic gates. All three are
  small. Then (3) a clean-room mode for external CLI harnesses, with H.3 and H.4. Items (5) an anchored LLM judge, (6)
  cluster-aware aggregation and (7) harness-evolution runs need a design first.

## What the paper does

The setup, as summarised for this document:

- **Question.** A "builder" is an LLM running inside its vendor's agent CLI. It sees a spec but no tasks, and writes
  an executor harness (H0). It then evolves that harness over four rounds (H1 to H4) using feedback from a dev set.
  It finally picks one version itself. All versions are also run on a held-out set.
- **Tasks.** 164 tasks from 37 ICLR 2025 papers with code: 98 dev tasks from 22 papers, and 66 held-out tasks from 15
  papers. The task types are literature (Lit), ideas (Idea), experiments (Exp) and writing (Write, text and figures).
  Everything runs on CPU. Leakage controls are a cutoff 14 days before each paper's first public appearance, a
  blind-prediction check and a leakage judge.
- **Builders.** Seven, each with its agent CLI version pinned: Opus 5.5 and Haiku 5.5 in Claude Code, GPT-6.1-sol and
  GPT-6 Luna in Codex CLI, Kimi K3 in Kimi Code, DeepSeek-V4.1-Flash in dsh, and Gemini 3.8 Flash in Gemini CLI. The
  executor is fixed (Haiku 5.5, low effort, a tool-free JSON endpoint). The judge is Opus 5.5 at medium effort, run as
  an agent.
- **Builder isolation.** Each builder gets a fresh empty working directory and HOME, with no user config, no skills and
  no project instruction files. Built-in tools are disabled, and four tools are offered (list, read, write, execute)
  inside the builder's own container. A transcript check rejects calls to tools that were not offered. There is no
  network, and inputs are read-only.
- **Scoring.** Deterministic gates run first: required files, schema, no leakage of source names, and cited files
  must exist. A missing required file scores the task 0. Then an LLM judge grades each rubric dimension from 0 to 4
  against written anchors. A grade of 3 or 4 must cite a passage the judge actually read, or the judge is run again.
  A "serious issue" caps the grade at 3. Public feedback goes back to the builder, and it cites only evidence the
  harness could see. A task scores q_i = m_i · (mean of its grades), where m_i is the gate result. Scores are averaged
  within a paper, then across papers, then across task types.
- **Build-Evolve Index (BEI).** BEI = 100 · ½(S0/4 + E), where S0 is the starting score and E = (S − S0)/(4 − S0) is the
  share of the available headroom that evolution recovered. The index is meant to separate building from evolving.
- **Statistics.** The paper reports no confidence intervals, no tests, no reruns and no seeds. Each version is run
  once per task. The only noise reference is a typical dev/held-out gap of 0.11.

## Results that matter for MAEF

The held-out results, from the summary. S0 is the score of H0 and S is the score of the self-selected version, both on
a 0 to 4 scale.

| Builder | S0 | S | BEI |
|---|---|---|---|
| Opus 5.5 (Claude Code) | 2.22 | 2.72 | 42 |
| Haiku 5.5 (Claude Code) | 0.33 | 2.70 | 36 |
| GPT-6.1-sol (Codex CLI) | 0.99 | 2.77 | 42 |
| GPT-6 Luna (Codex CLI) | 0.26 | 1.18 | 16 |
| Kimi K3 (Kimi Code) | 0.00 | 2.35 | 29 |
| DeepSeek-V4.1-Flash (dsh) | 0.00 | 2.04 | 26 |
| Gemini 3.8 Flash (Gemini CLI) | 0.00 | 0.82 | 10 |

The average over builders goes from 0.54 to 2.08. The summary's other results:

- **Starting point and gain.** The builder with the best H0 (Opus) gains least. Building and evolving look like
  distinct abilities.
- **Plateau.** Gains level off within a few rounds. Dev gains after that stop transferring to the held-out set.
- **Cost.** Evolved executors cost 1.6 to 6 times more per task. The summary quotes the paper as saying that no builder
  improved its score while lowering cost.
- **Code size and output.** Code size doubles. Its correlation with score is 0.25, and output tokens correlate with
  score at 0.72.
- **Model and agent are one unit.** The same model in Claude Code and in its native CLI gives different results.
  GPT-6.1-sol scores 2.77 held-out in its native CLI and 1.92 in Claude Code. The paper therefore treats the model and
  its agent harness as one unit under test.

Reading these with MAEF's statistics in mind: the paper gives no intervals and runs each task once. With 66 held-out
tasks, the differences between the H0 and selected scores are large compared with the 0.11 noise reference. The
smaller differences, such as Opus at 2.22 versus 2.72, would need a rerun band before anyone could say they are real.
The paper's own limits are 37 papers from one venue, and CPU-only tasks.

## What MAEF already covers

Each point was checked in the code or docs at this commit.

- **Repeated runs, paired statistics.** Runs are paired by instance `(seed, noise)`. `docs/STATISTICS.md` covers the
  percentile bootstrap, the sign-flip permutation test (exact up to 16 pairs, Monte Carlo above), and Holm correction
  across one report. A directional verdict needs the interval to exclude zero and an adjusted p-value of at most alpha.
  `within_noise` is not equivalence, and the statistics page says so.
- **Dev and held-out splits.** `spec.splits` is supported. `apps/api/maef_api/experiments/report.py` computes
  `by_split` (around lines 310 to 316), one family of comparisons per split, each corrected only among its own
  comparisons. Nothing compares a dev result with a held-out result.
- **Harness as a factor.** `runtime.harness` and `harness_options` exist (H.2, `docs/HARNESSES.md`). The harness is
  one of the things an arm can vary.
- **Model proxy.** H.1 sends every model call of every harness through the same accountant, so tokens, cost,
  transcripts and budget are measured the same way (`docs/HARNESSES.md`, Status).
- **Run manifests with digests.** Each run writes `run-manifest.json` before its first model call, with agent file
  digests, settings, prompts, tool definitions and harness version (`packages/contracts/CONTRACTS.md`, "Run manifest").
- **Served-model record and provider pinning.** `apps/api/maef_api/served.py` records what the provider said served
  each turn and whether it stayed the same. Provider pins are checked in `proxy.py` and `model_call.py`.
- **Cost guard.** `ceiling_usd` stops an experiment before it passes the ceiling (`experiments/run.py`).
- **Metrics.** `cost_usd`, token counts and latency are registered metrics (`docs/BENCHMARKS.md`).

What MAEF does not have: a judge metric, a gate that zeroes graded metrics when an output is missing, a quality-cost
view, a dev/held-out gap check, cluster-aware intervals, and a clean-room mode for external CLIs. The external
harness container today gets only the run's internal network and a read-only `/maef` (`docs/HARNESSES.md`), which
already keeps host files out. It does not yet keep out a CLI's own user config, skills or instruction files, and
`docs/HARNESSES.md` says H.3 and H.4 are not built.

## Proposed items

These are proposals, not commitments. Sizes are S (days), M (a week or two) and L (longer), and are my estimates, not
measured.

| # | Item | Size | Fits | Depends on |
|---|---|---|---|---|
| 1 | Quality-cost view in the experiment report | S | Phase 4.4 report | Nothing |
| 2 | Dev/held-out gap flag | S | `by_split` in `report.py` | Nothing |
| 3 | Clean-room isolation for external CLI harnesses | M | H.3 and H.4 | H.3, H.4 |
| 4 | Deterministic gates before graded metrics | S | Metric registry (4.1, 4.2) | Nothing |
| 5 | LLM-judge metric group with anchored rubrics | L | Metric registry | A design note |
| 6 | Cluster-aware aggregation | S to M | `experiments/stats.py` | Nothing |
| 7 | Harness-evolution runs and a build-versus-improve metric | L | Optimiser stream, agents-as-code aliases | Items 1 and 2 |

Notes:

1. **Quality-cost view.** For each arm, plot the mean score against the mean cost per run, and mark the Pareto frontier
   (arms that no other arm beats on both). Report run cost separately from any judge cost, so the two cannot be mixed.
   The data already exist in `cost_usd` and the score metrics.
2. **Dev/held-out gap flag.** When a spec has splits, report each arm's dev score minus its held-out score. Warn when
   an arm is directional on dev but not on held-out, or when the gap is larger than a noise reference the owner sets.
   It puts the dev and held-out results in one place, so the gap is visible without reading two tables side by side.
3. **Clean-room isolation.** A fresh HOME and workdir with no user config, skills, `CLAUDE.md` or `AGENTS.md` files, or
   plugins, unless the agent definition grants them. A tool allowlist. A transcript check that the harness called only
   tools it was offered. This would make "skills and plugins off" a real baseline instead of an assumption. It belongs
   with H.3 and H.4, because it needs the harness images to be built first.
4. **Deterministic gates.** Each task family declares `required_outputs`. A missing output sets the graded metrics to
   zero and is reported as a gate failure. The gate result is kept separate from the quality score, so a run that
   produced nothing cannot be read as a low-quality run. The paper does the same thing: a missing file scores 0.
5. **LLM-judge metric group.** Anchored rubrics, grades from 0 to 4 per dimension. A grade of 3 or 4 must cite evidence
   the judge read, and the judge is re-run when that rule is broken. The judge model is pinned, and its cost is
   recorded. Judge agreement with a human, or with a second judge, is checked on a sample before any number is
   reported. This needs a design note, and it raises the open question below.
6. **Cluster-aware aggregation.** Group instances by source paper, and resample clusters, so one source with many tasks
   does not dominate the interval. The current bootstrap resamples instances. With many tasks from one paper, that
   makes the intervals look narrower than the data support. The change belongs in `stats.py`, and it needs its own
   tests against a known reference.
7. **Harness-evolution runs.** Run an optimiser that edits an agent definition over several rounds, with each version
   saved as an agents-as-code version with an alias. Score the build and the improvement separately, with a metric in
   the spirit of BEI. This is the largest item and depends on items 1 and 2, because an evolved harness that costs more
   needs to be shown next to its score.

**Recommended now:** 1, 2 and 4. All three are small, and none needs a new dependency.
**Next:** 3, with H.3 and H.4.
**Later, needs design:** 5, 6 and 7.

## Open questions

- Should MAEF host an LLM judge at all? A judge adds cost, its own bias, and a model that has to be pinned and
  re-checked. The alternative is to keep grading deterministic and accept less coverage of Write and Idea tasks.
- Should MAEF reproduce a slice of HER-Bench as a benchmark family? That depends on the code being available and on
  checking its licence and leakage controls. The paper is CC BY 4.0. The code has not been checked.
- Who decides the noise reference for item 2? The paper uses one typical gap of 0.11. MAEF would need its own value,
  measured on its own tasks, not copied.

## Sources and verification status

Read:

- arXiv:2612.09903 (v1, 6 December 2026), through a summary written by a research agent. The summary covers the
  paper's main text and parts of its appendices. Appendices D to I were read only in part, so details from them are
  not included here.
- The repository files named above, at commit `940b63f` on branch `dev/her-bench`: `docs/HARNESS_SENSITIVITY.md` (the
  model for this document), `docs/STATISTICS.md`, `docs/HARNESSES.md`, `README.md`, and `report.py` (`by_split`).

Not verified:

- The paper's numbers (scores, BEI values, costs, model names and versions, task counts) come from the summary. They
  were not checked against arXiv.
- The code at `https://github.com/kekekawaii2839/her-bench` was not read.
- The summary's claim that the paper reports no seeds or reruns is taken from the summary, not from the paper itself.
- The MAEF proposals and size estimates are the orchestrator's analysis, and they have not been built or measured.
