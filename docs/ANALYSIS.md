# Analyse results in Python

The report answers one question per metric. If you want to look at the runs yourself, plot them or join them with other
data, get them as a table. One line:

```bash
maef experiment results <id> > runs.csv                       # csv to stdout
maef experiment results <id> --format jsonl -o runs.jsonl
maef experiment results <id> --format parquet -o runs.parquet  # needs the analysis extra
```

```python
from maef_api.analysis import load_experiment, paired_effect

df = load_experiment("<id>")  # from the API (MAEF_API_URL, MAEF_API_TOKEN)
df = load_experiment("my-experiment.tar.gz")  # or from `maef experiment export`
df = load_experiment("./maef-demo")  # or a project folder (what `maef demo --keep` leaves)
paired_effect(df, "hidden_pass_rate", "plain", "careful")
```

Install the extra for pandas and parquet: `uv pip install 'maef-control-plane[analysis]'` (`uv sync --extra analysis` in a
checkout). Without it the commands that need pandas or pyarrow say so and name the extra; the CSV and JSONL output need
neither.

## The table

One row per run, every attempt (a retried slot has a row per attempt), in a fixed order: arms in spec order, then seed,
noise level, repeat, attempt. The columns, in order:

| Column | Meaning |
|---|---|
| `experiment_id`, `run_id`, `arm` | identity |
| `agent`, `variant` | the arm's agent and its `@variant` |
| `factor_<name>` | the arm's level of each factor, for a factorial experiment |
| `task_family`, `seed`, `noise`, `split`, `repeat`, `attempt` | where the run sits in the plan. `(task_family, seed, noise)` is the instance. |
| `status`, `ending`, `ending_class` | how the run ended: the terminal reason, and its class (`agent`, `infrastructure`, `configuration`) |
| `counted` | true when the report uses the row (see below) |
| one column per metric | the value, empty when the run has none |
| `metric_versions` | JSON `{metric: version}`: which version of each metric the numbers are from (`@2` in the report) |
| `tokens_in`, `tokens_out`, `tokens_cache_read`, `tokens_cache_write` | tokens used |
| `reported_cost_usd` | cost the provider reported; empty if it reported none |
| `started_at`, `finished_at` | times |

The full definition is in `packages/contracts/CONTRACTS.md`. The same table is in every export bundle as `results.csv`.

## How the table maps to the report

The report does not use every row. It uses the rows with `counted == True`: the latest attempt of each slot, not
abandoned, that ended as the agent's own outcome (`ending_class == "agent"`). Runs lost to infrastructure or
configuration are in the table so you can see them, and are left out of the statistics ([STATISTICS.md](STATISTICS.md)).
Then it pairs the arms on the instance, averages the repeats of each arm on each instance first, takes `other - baseline`
per instance, and the effect is the mean of those differences.

`paired_effect(df, metric, arm_a, arm_b)` does exactly that, in the standard library, for `arm_a` as the baseline:

```python
>>> e = paired_effect(df, "hidden_pass_rate", "plain", "careful")
>>> e["n_pairs"], round(e["mean_diff"], 3)
(15, 0.406)
```

It returns `n_pairs`, `mean_diff`, `mean_baseline`, `mean_other`, how many instances only one arm had, and the
per-instance values (`instances`) to plot. It does not give the interval, p-value or verdict: those are the report's
bootstrap and permutation tests, and the number to check is the report's `diff.mean`. With held-out splits the report's
headline uses only the held-out seeds, and each split has its own table; pass `split="dev"` (or filter the frame on
`df.split`) to match one.

## The notebook

`examples/notebooks/first-experiment.ipynb` runs `maef demo --keep`, loads it with `load_experiment`, shows a per-arm
summary and a plot of the per-instance differences (matplotlib, skipped with a note if it is missing), recomputes the
effect with `paired_effect` and asserts it equals the report's. `tests/test_notebook.py` runs it in `make check`.
