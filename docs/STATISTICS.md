# Statistics

How MAEF compares two agent arms on one metric, what each number means, and how to recompute it. The code is
`apps/api/maef_api/experiments/stats.py`: pure functions, standard library only. Roadmap task 4.3.

Every number below comes from that module. Where this page says "the code does X", the module docstring and the
tests in `tests/test_experiment_stats.py` say the same thing.

## Why paired

Agent runs are not deterministic. Running the same task twice can give two different results, so one run per arm
says little. MAEF runs each arm on the same task instances. An instance is the pair `(seed, noise)`: the task seed
and the noise level. Both arms get the same instances, so differences between arms are not caused by one arm
drawing easier tasks.

Within one instance and one arm there can be several repeats. MAEF averages the repeats first and then compares the
averages. The instance mean is the unit that gets paired and resampled. Repeats of one instance are not independent
of each other, so counting each repeat as an independent sample would make the intervals too narrow.

## How many instances do I need?

**A directional verdict needs at least 6 instances, and in practice many more.** The smallest exact permutation
p-value with `n` instances is `2 / 2^n`, reached when every per-instance difference has the same sign. With
`n = 5` that is 0.0625, which is above 0.05, so no comparison can ever be `better` or `worse` at 95% confidence.

The Holm adjustment makes it harder. Every Holm-adjusted p-value is at least `m * p_min`, where `m` is the number
of comparisons in the report and `p_min = 2 / 2^n`. So a directional verdict is possible only when
`m * 2 / 2^n <= 0.05`:

| instances `n` | smallest p | max comparisons `m` that can be directional at 95% |
|---|---|---|
| 5 | 0.0625 | none |
| 6 | 0.031 | 1 |
| 7 | 0.016 | 3 |
| 8 | 0.0078 | 6 |
| 10 | 0.0020 | 25 |

This is a necessary condition, not a guarantee. The interval also has to exclude zero, and the real data have to be
consistent in sign.

Instances are `(seed, noise)` pairs, so the count is seeds times noise levels. Three seeds at two noise levels is
six instances.

If a comparison is `within_noise` because there are too few instances, that is the honest answer, not a failure of
the arms.

## Power and sample size: how many seeds and repeats

The instance count above says when a verdict is *possible*. Power says how likely it is to *find* an effect of a
given size. `maef experiment power` estimates that from a pilot experiment in the project's ledger:

```bash
maef experiment power --experiment <id> --metric hidden_pass_rate --effect 0.10
maef experiment power --experiment <id> --metric hidden_pass_rate --effect 0.10 --power 0.8 --alpha 0.05 --json
```

It reads every slot of the experiment (the latest attempt of each `(arm, seed, noise, repeat)`), takes the metric's
stored score per run, and splits the spread into two variance components:

- **within-instance** (repeat) SD: how much one instance varies when it runs again. Estimated by pooling the
  variance inside each `(arm, seed, noise)` group.
- **between-instance** SD: how much instance means differ beyond that repeat noise. Estimated as the variance of
  the instance means around their arm mean, minus `within^2 / repeats` (a method of moments estimate; never
  negative).

The paired comparison subtracts the same instance under both arms, so the between-instance part cancels and the
standard error of the difference is `sqrt(2) * within / sqrt(repeats)` over `n` instances. Power is the normal
approximation of the two-sided paired test (`stats.NormalDist`, no extra dependency):

```
power = P(|Z + effect * sqrt(n * repeats) / (sqrt(2) * within)| > z_{1-alpha/2})
```

The command prints a table of `(seeds, repeats)` pairs that reach the target, with the number of runs
(`arms x seeds x noise levels x repeats`) and the cost at the pilot's mean reported cost per run. It keeps the
trade-off: the cheapest pair first, then only pairs that use fewer repeats. Below 5 distinct seeds the variance
estimate is unreliable and the command says so; run a larger pilot.

`maef experiment plan SPEC.yaml --power-from <id>` prints the minimum detectable effect for the spec's own size
(`instances x repeats`) per spec metric, from the same pilot, or says that no variance data exists:

```
MDE = (z_{1-alpha/2} + z_{power}) * sqrt(2) * within / sqrt(instances * repeats)
```

Limits: the normal approximation is optimistic for very few instances (the permutation test is more conservative),
the estimate assumes the pilot and the planned experiment have the same variance, and metric values outside the
pilot's range (for example a ceiling at 1.0) can shrink the observed variance.

## Data

The input is a list of `Observation(arm, seed, noise, repeat, value)`. One observation is one graded run of one arm
on one instance.

- `value` may be `None`. A `None` means the run has no score for that metric (for example, it was lost to an
  infrastructure failure). `None` values are skipped and counted in `dropped.none_values`.
- Only complete pairs are used. An instance is used when both arms have at least one non-`None` value on it.
  `n_pairs` is the number of such instances.
- `dropped.baseline_only` is the number of instances where the baseline has a value but the other arm does not.
  `dropped.other_only` is the same count for the other arm. Both are per instance, not per observation.
- `dropped.none_values` counts every `None` observation for the two arms, including `None`s on instances that were
  still used for other repeats. It is an observation count, so it can overlap with the two instance counts: an
  instance where one arm is all `None` is counted in `*_only` and its `None`s are counted in `none_values`.

Input order does not matter. Instances are sorted before anything is computed (see Reproducibility).

## Mean difference and its interval

For each complete-pair instance `i`, with the instance means `b_i` (baseline) and `o_i` (other):

```
d_i = o_i - b_i
diff.mean = mean(d) = (d_1 + ... + d_n) / n
```

A positive `diff.mean` means the other arm scored higher on average on this metric.

The interval is a percentile bootstrap that resamples instances, not repeats:

1. Create a generator `random.Random(seed)`, where `seed` is the comparison's `boot_seed`.
2. Repeat `n_boot` times (default 10,000): draw `n` instance indices from `0..n-1` with replacement, and record the
   mean of `d` over those indices.
3. Sort the `n_boot` recorded means. For `ci = 0.95` (the default), `alpha = (1 - ci) / 2 = 0.025`.
4. The interval is `[q(alpha), q(1 - alpha)]` of the sorted means.

Quantiles use numpy's default `linear` method. For sorted values `x` of length `B` and quantile `q`, set
`h = q * (B - 1)`. The result is:

```
x[floor(h)] + (h - floor(h)) * (x[ceil(h)] - x[floor(h)])
```

Why instances and not repeats: the instance is the unit that was actually sampled from the task distribution.
Resampling repeats would pretend that the repeats of one instance are independent tasks.

Why an interval: a single mean hides how sure we are. Two comparisons with the same mean difference can differ
completely in how much the data can support it. The interval shows the range of mean differences consistent with
the data under resampling. It is an approximation: with few instances it can be too narrow or too wide.

## Per-arm means and intervals

Each arm reports `mean` (the mean of its instance means over the complete-pair instances), and a bootstrap interval
for that mean, in the same way as above.

Both arms use the same resampled instance indices in each bootstrap iteration. Those draws come from a separate
generator, `random.Random(f"{seed}:arm")`. So the two arm intervals describe the same instance set, and the
uncertainty in the two arms is correlated, as it should be for paired data.

The arm intervals are not the basis of the difference interval. The difference interval comes from its own
generator, and its width is not the difference of the arm widths.

`n_instances` is the number of complete-pair instances. `n_obs` is the number of non-`None` observations on those
instances.

## Effect size d_z

```
sd(d)  = sample standard deviation of d_1..d_n, with ddof = 1
d_z    = mean(d) / sd(d)
```

This is the paired version of Cohen's d. It measures how large the mean difference is compared with how much the
differences vary from instance to instance. The paired t statistic is `d_z * sqrt(n)`. The tests check this
identity against `scipy.stats.ttest_rel`.

How to read it: `d_z = 1` means the mean difference equals one standard deviation of the per-instance differences.
A large `d_z` with few instances can still be noise. `d_z` has no interval in this code, so use `diff` for the
uncertainty and `d_z` only as a description of consistency.

Rule-of-thumb labels (0.2 small, 0.5 medium, 0.8 large) come from Cohen and are only rough guides. They were made
for other kinds of data. Do not use them as cut-offs for a verdict. Verdicts come from the interval and the p-value
(see Verdicts).

Zero variance. `zero_variance` is `True` whenever `sd(d) == 0` with `n >= 2`. Then:

- `mean(d) = 0` (every difference is zero): `d_z = 0.0`.
- `mean(d) != 0` (the arms differ by the same non-zero amount on every instance): `d_z = None`. The code does not
  return `+inf` or `-inf`, because the ratio is undefined and JSON cannot carry infinity reliably. The verdict and
  interval are still computed from `diff`.

Otherwise `zero_variance` is `False` and `d_z = mean(d) / sd(d)`. When `n < 2`, `d_z` is `None` and
`zero_variance` is `False`.

## Risk difference

For binary metrics (pass or fail, `binary=True`), each run scores 0 or 1. With repeats averaged within an
instance, each instance mean is that instance's pass rate. The mean of those pass rates is the pass rate of an arm.

`risk_difference` is therefore the difference of pass rates: the same numbers as `diff`, reported under a name that
fits pass/fail metrics. Its interval is identical to `diff`'s. It is `None` for non-binary metrics. A binary metric
with any value outside {0, 1} raises `ValueError` (see Validation).

## Spread across repeats

`repeat_sd` is computed per arm:

```
v_i      = sample variance of the repeats of instance i, for instances with at least 2 repeats
repeat_sd = sqrt( mean over those instances of v_i )
```

It is the root of the average within-instance variance, which is a pooled standard deviation across instances.
It is `None` when no instance has two or more repeats in that arm.

A large `repeat_sd` means the model is noisy on the same task: rerunning one instance gives quite different results.
It says nothing about whether the arms differ. It is shown so that run-to-run noise is visible next to the
comparison, not hidden inside it. Compare it with the spread of `d` to see how much of the variation is run-to-run
noise and how much is across instances.

## Permutation p-value

The p-value tests whether the mean difference could be zero. The null hypothesis says that for each instance the
two arms are exchangeable, so each `d_i` is equally likely to have either sign. The test statistic is `|mean(d)|`:

```
p = (number of sign patterns s with |sum_i s_i * d_i| >= |sum(d)|) / (number of patterns)
```

The test is two-sided. The comparison uses a relative tolerance of `1e-12` (times the sum of `|d_i|`, at least 1)
so that floating-point rounding does not change a tie.

- Exact, when `n_pairs <= 16`: all `2^n` sign patterns are enumerated. For `n = 16` that is 65,536 patterns.
- Monte Carlo, when `n_pairs > 16`: `n_boot` random sign patterns are drawn from `random.Random(f"{seed}:perm")`.
  The p-value is `(count + 1) / (n_boot + 1)`, where `count` is the number of draws at least as extreme as the
  observed value. The `+1` in numerator and denominator keeps the estimate above zero, since a finite random
  sample cannot prove that a p-value is exactly zero. The smallest value it can report is `1 / (n_boot + 1)`.

Two limits follow from the design. With `n` instances, the smallest exact p-value possible is `2 / 2^n` (see How
many instances do I need?). And the p-value answers a different question from the interval: the interval is about
the size of the mean difference, and the p-value is about whether the data are compatible with no difference.

`p_value` is `None` when `n_pairs < 2`.

## Multiple comparisons

A report compares every non-baseline arm to the baseline on every metric. With many comparisons, some will look
significant by chance. `compare_all` adjusts the p-values with Holm-Bonferroni:

1. Take the non-`None` p-values and sort them ascending: `p_(0) <= ... <= p_(m-1)`, with `m` of them.
2. Adjusted value for rank `k` (0-based): `min(1, (m - k) * p_(k))`.
3. Make the adjusted values monotone: each is at least the one before it in the sorted order (a running maximum).

The result is `p_adjusted` on each comparison. Holm controls the family-wise error rate (the chance of at least one
false positive) over the tests it is applied to. It is never less powerful than plain Bonferroni.

How `n_comparisons` is counted: it is `(number of metrics) x (number of arms - 1)`, and it counts every comparison
in the report. The Holm step uses `m`, the number of comparisons that have a p-value. A comparison with fewer than
two complete pairs has no p-value, so `m` can be smaller than `n_comparisons`. The two numbers are not the same
thing; the report carries both.

The correction covers one report only. Separate experiments are not corrected together (see Limits).

## Verdicts and wording

A directional verdict (`better`, `worse`, `higher` or `lower`) needs both conditions:

1. The bootstrap interval of `diff` excludes zero.
2. The p-value is at most `alpha = 1 - ci` (0.05 at the default `ci = 0.95`).

In `compare` on its own, the p-value is `p_value`. In `compare_all`, it is the Holm-adjusted `p_adjusted`, so a
report with many arms and metrics cannot manufacture a `better`. If either condition fails, the verdict is
`within_noise`. If there are fewer than 2 complete pairs, it is `insufficient_data`.

The direction, when there is a directional verdict, is the sign of `diff.mean`:

- with `higher_is_better` set: `better` if the direction matches it, else `worse`;
- with `higher_is_better = None`: `higher` or `lower`, with no judgement of good or bad.

`verdict_reason` explains a non-directional verdict. It is `None` when the verdict is directional:

| `verdict_reason` | verdict | meaning |
|---|---|---|
| `None` | `better`, `worse`, `higher`, `lower` | the interval excludes zero and p is at most alpha |
| `interval_covers_zero` | `within_noise` | the bootstrap interval contains 0 |
| `interval_and_test_disagree` | `within_noise` | `compare` alone: the interval excludes 0 but `p_value > alpha` |
| `not_significant_after_correction` | `within_noise` | `compare_all`: the interval excludes 0 but `p_adjusted > alpha` |
| `insufficient_pairs` | `insufficient_data` | fewer than 2 complete pairs |

If the interval covers zero, the report never says one arm is better. `within_noise` means the data do not separate
the arms at this confidence level, after any correction. It does not show the arms are equal. A comparison can be
`within_noise` with a large mean difference, if the instances are few or the differences vary widely.

Wording is a single line built from the verdict. Examples:

```
B vs A on m: +2.00 (95% CI +1.00 to +3.00), better (n=6 instances)
B vs A on m: +1.00 (95% CI +0.20 to +1.80), within noise after correction for 4 comparisons (n=12 instances)
B vs A on m: +2.00 (95% CI +1.00 to +3.00), within noise (interval excludes 0 but the permutation test is not significant) (n=3 instances)
B vs A on m: insufficient data (n=1 instance, need at least 2)
```

"After correction" appears only when correction was the reason for the verdict. That is the case when
`verdict_reason` is `not_significant_after_correction`: in `compare_all`, the interval excludes 0 but `p_adjusted` is
above alpha. Then the wording says "after correction for N comparisons", where N is the number of comparisons in the
report, not `m`. That form needs more than one comparison; a single comparison uses the plain `within noise`. Every
other `within_noise` verdict, including `interval_covers_zero`, uses the plain `within noise` wording. The
parenthesised explanation appears only for `interval_and_test_disagree`.

The minus sign is U+2212. Values are rounded to two decimals, and a value that rounds to zero is shown as `0.00`.

## Validation

These raise `ValueError`:

- `n_boot < 1`.
- `ci` outside the open interval (0, 1).
- `binary=True` and a value outside {0, 1} for the baseline or other arm.

## Reproducibility

- `boot_seed` is the seed for the difference bootstrap. Each comparison in `compare_all` gets its own seed from
  `derive_seed(seed, metric, other)`: the first 8 bytes of `sha256("seed|metric|other")`, read as a big-endian
  integer. It uses sha256, not Python's `hash()`, which is randomised per process. Different comparisons therefore
  do not share draws.
- The per-arm and permutation draws use string seeds (`"{seed}:arm"`, `"{seed}:perm"`), which Python's `random`
  hashes in a fixed way.
- Instances are sorted by `(seed, noise)` before resampling. Instance means use `math.fsum`, and the sample variance
  comes from `statistics.variance`. So the order of observations in the input does not change any result.
- Every result echoes `boot_seed`, `n_boot` and `ci`. With the same input and parameters, `to_dict()` serialised with
  `json.dumps(..., sort_keys=True)` is byte-identical. A different `seed` gives different intervals.

Caveat: the draws come from Python's `random` module. Its documentation does not guarantee that the stream stays the
same across Python releases. Upgrading Python can change the intervals and p-values in the last digits, or more if
the Monte Carlo draws change. Pin the Python version when you need to reproduce a published report exactly.

## A worked example

This is the hand-computed example from `tests/test_experiment_stats.py` (`HAND`). Three instances, one or two repeats
per arm:

```
instance   A repeats   A mean   B repeats   B mean   d = B - A
(0,0)      [2, 4]        3     [5, 7]         6        3
(1,0)      [4]           4     [4, 8]         6        2
(2,0)      [5, 7]        6     [7]            7        1
```

- `arms.A.mean = (3 + 4 + 6) / 3 = 13/3`, and `arms.B.mean = (6 + 6 + 7) / 3 = 19/3`.
- `diff.mean = mean(3, 2, 1) = 2.0`.
- `sd(d) = sqrt(((3-2)^2 + (2-2)^2 + (1-2)^2) / (3-1)) = sqrt(1) = 1`, so `d_z = 2 / 1 = 2.0` and
  `zero_variance = False`.
- `p_value`: `|sum(d)| = 6`. Of the 8 sign patterns, only all-plus (sum 6) and all-minus (sum -6) reach 6. So
  `p = 2/8 = 0.25`.
- `repeat_sd` for A: the within-instance variances are `var(2, 4) = 2` and `var(5, 7) = 2`, so
  `repeat_sd = sqrt((2 + 2) / 2) = sqrt(2)`. For B: `var(5, 7) = 2` and `var(4, 8) = 8`, so
  `repeat_sd = sqrt(5)`. Instances with a single repeat in an arm, `(1,0)` for A and `(2,0)` for B, have no
  variance and are not in that arm's average.
- Bootstrap interval for `diff` (default `n_boot = 10,000`, `seed = 0`): `[1.0, 3.0]`. There are only 3^3 = 27
  equally likely ordered draws of three instances. The two most extreme mean differences, 1 (all three draws are
  instance `(2,0)`) and 3 (all three are instance `(0,0)`), each have probability 1/27, about 3.7%. That is more
  than the 2.5% in each tail, so both percentiles land on the extremes.
- Per-arm intervals from the same run: A `[3.0, 6.0]` and B `[6.0, 7.0]`.
- Verdict: the interval `[1.0, 3.0]` excludes zero, but `p = 0.25` is above alpha = 0.05. So the verdict is
  `within_noise` with `verdict_reason = interval_and_test_disagree`. The wording is:

```
B vs A on m: +2.00 (95% CI +1.00 to +3.00), within noise (interval excludes 0 but the permutation test is not significant) (n=3 instances)
```

This is the point of the p-value check. With three instances the interval looks clean, but no sign pattern can
produce a p-value below 0.25, so the data cannot support a directional claim. Three instances is only a smoke test.

## In the experiment report

The experiment report (see "Experiment report" in `packages/contracts/CONTRACTS.md`) calls `compare_all` once per
family:

- The baseline is the first arm of the spec (`arms_order[0]`). Every other arm is compared with it on every metric.
- The per-arm figures (mean, interval, repeat SD) use the common instances: those where every arm in the family has
  a value. They use one bootstrap shared by all arms, so they do not depend on arm order. The comparisons still
  pair each other arm with the baseline. A comparison's `diff` and verdict are not changed by this.
- Holm correction runs over the comparisons of one family. The main report is one family. With `splits`, each split
  is its own family: its statistics use only that split's seeds, and its p-values are corrected only among that
  split's comparisons.
- Only registry metrics can be binary or have a known direction. An external metric has no `higher_is_better`, so its
  verdict is `higher` or `lower`.
- `by_noise` is descriptive. It gives the mean and `n` per arm at each noise level, for outcome-group metrics only. It
  has no intervals, no tests and no verdicts.

## Held-out splits: why the headline never uses dev

Seeds are the task instances an agent is measured on. If you tune an agent (its prompt, its skills, its settings)
against a set of seeds and then report the score on the same seeds, the result is optimistic. The tuning has fitted
those seeds, so the interval is too narrow for the claim. More tuning makes this worse. This is seed overfitting,
and the intervals in this document do not correct for it.

Every seed of a task family therefore has one of three roles (see "Held-out seed splits" in
`packages/contracts/CONTRACTS.md`):

- **dev** (about 60% of seeds): tune on it. Its scores are the only ones the agent optimiser may see.
- **validation** (about 20%): choose between candidates on it. Each choice is made on seeds the candidate was not
  tuned on, but it is still used more than once, so it is not final.
- **test** (about 20%): report the final claim on it, once. Each use is recorded, because every use spends some of
  the test seeds' value as evidence.

The headline comparison (the arms and comparisons at the top of the report) uses validation and test seeds only.
Dev is kept out of it on purpose. A dev result is the agent that was tuned, so it is biased upwards and says little
about new seeds. The dev statistics are still shown, in `by_split`. When a spec selects dev only, the report sets
`headline_scope: dev_only` and gives no verdict, because there is nothing held out to judge.

An **unacknowledged** test-split use is a use of the test seeds for a spec that did not declare its splits (a legacy
spec with hash-rule test seeds). It ran, and it is recorded, but nobody stated why. Do not present its numbers as a final
claim. Set `split:` in the spec to avoid the use, or acknowledge it with
`--use-test-split --reason "..."` when the test split is the point of the run.

## Limits

- The statistics cannot fix a benchmark that does not measure the right thing. If the tasks do not represent the
  behaviour you care about, a precise interval describes the wrong quantity.
- With few instances the intervals are wide and the smallest achievable p-value is large. The percentile bootstrap
  also tends to be too narrow for small `n`. Treat small-`n` results as direction only, and see How many instances do
  I need?
- Seeds are assumed exchangeable: each seed is treated as an equally representative draw from the task distribution.
  If seeds differ systematically (for example, the first seeds are easier), the intervals do not capture that.
- There is no correction across separate experiments. Holm applies to one report. Running many experiments and
  reporting the one that looks best is not corrected for.
- The comparisons here are each arm against the baseline, and they do not attribute a difference to a single factor.
  To split a difference between factors, use a factorial design and `maef experiment attribute`, described in the
  next section.

## Which part drives the result: factorial designs and attribution

The comparisons above answer "is arm B better than arm A?". If arm B changes several things at once (a skill, a
tool, a model), that answer does not say which change did the work. A factorial design answers that question.

**Why not one factor at a time.** The usual approach changes one factor from a base, then another, and so on. This
needs a separate comparison for each factor, and it cannot show whether one factor's effect depends on another. A
full factorial runs every combination of the levels. With two factors at two levels there are four arms: the base,
the first change alone, the second change alone, and both. Every run contributes to the estimate of every factor, so
the same number of runs gives a more precise answer for each factor than one at a time would.

**Interactions.** An interaction means that one factor's effect depends on the level of another. For example, a
python skill might help a weaker model a lot and a stronger model not at all. Then "the skill helps" is true for one
model only. An average over both models would describe neither. MAEF estimates every two-way interaction, so a
pattern like this shows up as its own term.

**Fractions and aliasing.** A full factorial grows as 2^k arms: seven two-level factors give 128. A fraction runs a
regular part of the full design, such as one half (`fraction: 1/2`) or one quarter. The price is aliasing: some
effects are mixed together in the data, so the data cannot tell them apart. Take three two-level factors A, B and C
and run a half fraction, 2^(3-1), so 4 of the 8 combinations. The generator is C = AB. The defining relation is
I = ABC, so the column for C is the same as the column for A times B. The effect of C cannot be separated from the
A:B interaction. The design has resolution III: main effects are mixed only with two-way interactions, never with
other main effects. Here is what `maef experiment plan` prints for that design (the spec is in `docs/RUNNING.md`):

```text
fraction 1/2: 2^(3-1) design, 4 arms, resolution III
factors: A=skill, B=tool, C=profile
generators: C=AB
defining relation: I=ABC
confounded effects (up to 2-way; each line cannot be told apart):
  profile = skill:tool
  skill = tool:profile
  tool = skill:profile
aliases of order 3 and higher are not listed; the generators are the standard minimum-aberration ones
```

Fractions use the standard minimum-aberration generators (Box, Hunter and Hunter; Montgomery's tables). They exist for
up to seven factors, and every factor must have exactly two levels. Factors are lettered A, B, C ... in file order.
`plan` and `estimate` print the generators, the defining relation, the resolution and the aliases up to two-way.

**The models.** Effects are coded so that they sum to zero. For a two-level factor the coefficient is half the usual
difference, so the output also reports the full difference (second level minus first) with its interval. A term the
data cannot separate, because of a fraction or a missing cell, is not estimated. It is listed as `aliased_with`.

- Continuous metric: a linear mixed model (REML) with a random intercept per instance, fitted to each arm's mean on
  each instance. An instance is a `(seed, noise)` pair, and the arms share instances, so the instance is the unit of
  noise to model. Intervals are Wald intervals.
- Binary metric (a pass or fail per run): a logistic GEE with an exchangeable correlation, clustered by instance,
  fitted to the run rows. Its coefficients are population-averaged log-odds: the effect on the average instance, not
  on one particular instance. The intervals use the bias-reduced (Mancl-DeRouen) sandwich covariance, which stays
  sensible when the working correlation is wrong and when there are few instances. A GEE has no variance components,
  so for a binary metric the variance shares come from a linear mixed model on the 0/1 cell means. The output labels
  them that way. A Bayesian mixed logistic model was not used because its variational posterior is known to
  understate uncertainty.

**Reading the output.**

- Each term has an estimate, a 95% interval, a p-value and a verdict. "within noise" means the interval covers zero,
  so the data do not separate the term from zero. It does not show that the factor has no effect.
- Variance shares split the variation into the factors and interactions together, the instances, and the residual.
  A large residual share means the runs are noisy whatever the design. A large instance share means the tasks differ
  more than the factors do.
- Each cell shows its runs, instances and mean. `missing cells` lists the arms with no finished scored run.
  `balanced` is true only when no cell is missing and every cell has the same number of runs.
- Warnings say when there are fewer than 6 instances (the intervals are then unreliable), when the model did not
  converge, which terms are aliased, and when the experiment is not finished.

**Coverage check.** The coverage test simulates 200 datasets for each model, with known true effects, and counts how
often the 95% intervals contain the truth. It is marked `slow` and runs with `pytest -m slow`. It asserts that every
term is covered at least 90% of the time. The author's recorded coverage is below. The test does not print these
numbers. Terms are, in order, main effect A, main effect B and the A:B interaction.

- Linear model: 0.975, 0.935, 0.95.
- Binary model: 0.935, 0.935, 0.93.

**Running a factorial experiment.** Factorial experiments run end to end. `maef experiment run` accepts a factorial spec,
each generated arm's runs carry their inline overlay, and `maef experiment attribute` reads the finished runs.

## How it is checked

The tests in `tests/test_experiment_stats.py` check the module against independent references:

- Bootstrap percentile interval against `numpy.percentile` (default `linear`) on the same resampled means, with an
  absolute tolerance of `1e-12`. This checks the resampling and the percentile definition exactly.
- Bootstrap interval against `scipy.stats.bootstrap` (method `percentile`, 20,000 resamples, 30 normal draws). Both
  are Monte Carlo, so the test allows `0.12 * se`, where `se` is the standard error of the mean. That is about four
  times the expected Monte Carlo difference between two independent estimates.
- `d_z * sqrt(n)` against `scipy.stats.ttest_rel`, with an absolute tolerance of `1e-9`.
- Exact permutation p-value against brute-force enumeration and `scipy.stats.permutation_test` (exact,
  `n_resamples = inf`), with an absolute tolerance of `1e-9`, on 7 pairs.
- Monte Carlo p-value: all 20 differences are positive, so only the all-plus and all-minus patterns reach the
  observed value, and no random draw hits them. The result must be exactly `(0 + 1) / (500 + 1) = 1 / 501`,
  with tolerance `1e-12`.
- Holm adjustment against a worked case (`[0.01, 0.04, 0.03, 0.005]` gives `[0.03, 0.06, 0.06, 0.02]`).
- Hand example above: means, `diff`, `d_z`, p-value and `repeat_sd`, with tolerance `1e-9`.
- Repeat runs, shuffled input, and a different seed, for byte-identical output and seed sensitivity.
- Dropped counts and complete-pair selection, the binary risk difference, verdict and wording rules, and the
  zero-variance cases.

`tests/test_docs_claims.py` checks only the event types named in `docs/BUDGETS_OBSERVABILITY.md`. It does not check
this document.
