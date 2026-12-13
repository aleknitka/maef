_This example was generated from fake data (a test fixture): the numbers mean nothing._

# Does B beat A?

> **Warnings**
>
> - split validation: fewer than 6 instances: no comparison can be significant at 95%; see docs/STATISTICS.md
> - split test: fewer than 6 instances: no comparison can be significant at 95%; see docs/STATISTICS.md
> - arm b: 1 run(s) were served inconsistently between turns; see served_model
> - arm b was served by 2 different providers; see served_model

|  |  |
| --- | --- |
| Experiment | report-demo-000000000000 (spec agents-ab) |
| Spec digest | 09729b6f73a7 |
| Git rev | abc1234def56 |
| Status | finished |
| Baseline arm | a |
| Arms | a, b |
| Metrics | success@2, turns@1, style |
| Bootstrap | 2000 resamples, seed 7, 95% intervals |
| Served model | inconsistent in arm b |
| Generated | 2026-12-13T00:00:00+00:00 |

Cells show mean [95% CI] over task instances (repeats averaged), then the SD between repeats.

## Arms (validation and test only)

| metric | a (baseline) | b |
| --- | --- | --- |
| success@2 | 0.25 [0.0625, 0.438], sd 0.5 | 0.938 [0.812, 1], sd 0.25 |
| turns@1 | 2 [2, 2], sd 0 | 2 [2, 2], sd 0 |
| style | 3 [3, 3], sd 0 | 3.75 [3.67, 3.83], sd 0 |

## Comparisons against the baseline

| metric | comparison | diff [95% CI] | d_z | p_adj | verdict |
| --- | --- | --- | --- | --- | --- |
| success@2 | b vs a | +0.688 [+0.562, +0.875] | 2.66 | 0.0234 | better |
| turns@1 | b vs a | 0 [0, 0] | 0 | 1 | within_noise |
| style | b vs a | +0.75 [+0.675, +0.825] | 6.27 | 0.0234 | higher |

- b vs a on success: +0.69 (95% CI +0.56 to +0.88), better (n=8 instances)
- b vs a on turns: 0.00 (95% CI 0.00 to 0.00), within noise (n=8 instances)
- b vs a on style: +0.75 (95% CI +0.68 to +0.82), higher (n=8 instances)

## By split

### validation (seeds 1, 2)

| metric | a (baseline) | b |
| --- | --- | --- |
| success@2 | 0.25 [0, 0.5], sd 0.5 | 1 [1, 1], sd 0 |
| turns@1 | 2 [2, 2], sd 0 | 2 [2, 2], sd 0 |
| style | 3 [3, 3], sd 0 | 3.65 [3.6, 3.7], sd 0 |

| metric | comparison | diff [95% CI] | d_z | p_adj | verdict |
| --- | --- | --- | --- | --- | --- |
| success@2 | b vs a | +0.75 [+0.5, +1] | 2.6 | 0.375 | within_noise |
| turns@1 | b vs a | 0 [0, 0] | 0 | 1 | within_noise |
| style | b vs a | +0.65 [+0.6, +0.7] | 11.3 | 0.375 | within_noise |

- b vs a on success: +0.75 (95% CI +0.50 to +1.00), within noise after correction for 3 comparisons (n=4 instances)
- b vs a on turns: 0.00 (95% CI 0.00 to 0.00), within noise (n=4 instances)
- b vs a on style: +0.65 (95% CI +0.60 to +0.70), within noise after correction for 3 comparisons (n=4 instances)

### test (seeds 3, 4)

| metric | a (baseline) | b |
| --- | --- | --- |
| success@2 | 0.25 [0, 0.5], sd 0.5 | 0.875 [0.625, 1], sd 0.354 |
| turns@1 | 2 [2, 2], sd 0 | 2 [2, 2], sd 0 |
| style | 3 [3, 3], sd 0 | 3.85 [3.8, 3.9], sd 0 |

| metric | comparison | diff [95% CI] | d_z | p_adj | verdict |
| --- | --- | --- | --- | --- | --- |
| success@2 | b vs a | +0.625 [+0.5, +0.875] | 2.5 | 0.375 | within_noise |
| turns@1 | b vs a | 0 [0, 0] | 0 | 1 | within_noise |
| style | b vs a | +0.85 [+0.8, +0.9] | 14.7 | 0.375 | within_noise |

- b vs a on success: +0.62 (95% CI +0.50 to +0.88), within noise after correction for 3 comparisons (n=4 instances)
- b vs a on turns: 0.00 (95% CI 0.00 to 0.00), within noise (n=4 instances)
- b vs a on style: +0.85 (95% CI +0.80 to +0.90), within noise after correction for 3 comparisons (n=4 instances)

## By noise level (descriptive, no tests)

| metric | noise | a | b |
| --- | --- | --- | --- |
| success@2 | 0 | 0.25 (n=8) | 1 (n=8) |
| success@2 | 1 | 0.25 (n=8) | 0.875 (n=8) |

## Losses

| arm | infrastructure losses | abandoned | agent failures |
| --- | --- | --- | --- |
| a | 0 | 0 | 0 |
| b | 0 | 0 | 0 |
| total | 0 | 0 | 0 |

## Cost

| arm | spent |
| --- | --- |
| a | $0.1600 |
| b | $0.3200 |
| total | $0.4800 |

ceiling $5.00; stopped on the ceiling: no.
