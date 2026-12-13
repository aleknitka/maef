"""Paired experiment statistics (`maef_api.experiments.stats`). scipy and numpy are dev-only cross-checks."""

# ruff: noqa: S311
import itertools
import json
import math
import random

import numpy as np
import pytest
from scipy import stats as sps

from maef_api.experiments.stats import (
    Observation,
    compare,
    compare_all,
    holm_adjust,
)


def _obs(arm: str, values: dict[tuple[int, int], list[float | None]]) -> list[Observation]:
    return [Observation(arm, seed, noise, r, v) for (seed, noise), vs in values.items() for r, v in enumerate(vs)]


def _paired(b: list[float], o: list[float]) -> list[Observation]:
    return _obs("A", {(i, 0): [x] for i, x in enumerate(b)}) + _obs("B", {(i, 0): [x] for i, x in enumerate(o)})


# Hand example. Instances (seed, noise): (0,0), (1,0), (2,0).
#   A: i0 [2,4] -> 3     i1 [4]   -> 4    i2 [5,7] -> 6
#   B: i0 [5,7] -> 6     i1 [4,8] -> 6    i2 [7]   -> 7
#   d = B - A = [3, 2, 1]; mean(d) = 2; sample var = ((1)^2 + 0 + (1)^2)/2 = 1, sd = 1; d_z = 2.
#   Exact sign-flip p: |sum| >= 6 only for all-plus and all-minus: 2 of 8 patterns -> 0.25.
#   repeat_sd: A variances: i0 var(2,4)=2, i2 var(5,7)=2 -> sqrt(mean)=sqrt(2).
#              B variances: i0 var(5,7)=2, i1 var(4,8)=8 -> sqrt(5).
HAND = _obs("A", {(0, 0): [2, 4], (1, 0): [4], (2, 0): [5, 7]}) + _obs(
    "B", {(0, 0): [5, 7], (1, 0): [4, 8], (2, 0): [7]}
)


def test_stats_hand_example():
    c = compare(HAND, "A", "B", metric="m", higher_is_better=True, n_boot=2000)
    assert c.n_pairs == 3
    assert c.arms["A"].mean == pytest.approx(13 / 3, abs=1e-9)
    assert c.arms["B"].mean == pytest.approx(19 / 3, abs=1e-9)
    assert c.diff.mean == pytest.approx(2.0, abs=1e-9)
    assert c.d_z == pytest.approx(2.0, abs=1e-9)
    assert c.p_value == pytest.approx(0.25, abs=1e-9)
    assert c.arms["A"].n_obs == 5 and c.arms["B"].n_obs == 5
    assert c.arms["A"].repeat_sd == pytest.approx(math.sqrt(2), abs=1e-9)
    assert c.arms["B"].repeat_sd == pytest.approx(math.sqrt(5), abs=1e-9)
    assert c.risk_difference is None
    assert c.boot_seed == 0 and c.n_boot == 2000


def test_stats_repeat_sd_none_without_repeats():
    c = compare(_paired([1, 2, 3], [2, 3, 5]), "A", "B", metric="m", higher_is_better=True, n_boot=100)
    assert c.arms["A"].repeat_sd is None and c.arms["B"].repeat_sd is None


D30 = [float(x) for x in np.random.default_rng(7).normal(0.4, 1.0, 30)]


def test_stats_bootstrap_ci_matches_numpy_percentile_exactly():
    # Re-do the resampling here with the same random.Random draws, then take numpy's default percentiles.
    d = D30
    n, n_boot, seed = len(d), 3000, 11
    rng = random.Random(seed)
    means = []
    for _ in range(n_boot):
        idx = rng.choices(range(n), k=n)
        means.append(sum(d[i] for i in idx) / n)
    lo, hi = np.percentile(means, [2.5, 97.5])
    c = compare(_paired([0.0] * n, d), "A", "B", metric="m", higher_is_better=True, n_boot=n_boot, seed=seed)
    assert c.diff.ci_low == pytest.approx(lo, abs=1e-12)
    assert c.diff.ci_high == pytest.approx(hi, abs=1e-12)


def test_stats_bootstrap_ci_close_to_scipy_bootstrap():
    # Both are Monte Carlo percentile bootstraps. Each end is a quantile of B draws, with standard error about
    # 2.67 * se_boot / sqrt(B) (q = 0.025, normal approx); two independent estimates differ by sqrt(2) times
    # that. With B = 20000 that is ~0.027 * se_boot; we allow 0.12 * se_boot (over four sigma).
    d = np.array(D30)
    n_boot = 20_000
    c = compare(_paired([0.0] * len(d), list(d)), "A", "B", metric="m", higher_is_better=True, n_boot=n_boot)
    ref = sps.bootstrap((d,), np.mean, method="percentile", confidence_level=0.95, n_resamples=n_boot, random_state=1)
    se = d.std(ddof=1) / math.sqrt(len(d))
    assert c.diff.ci_low == pytest.approx(ref.confidence_interval.low, abs=0.12 * se)
    assert c.diff.ci_high == pytest.approx(ref.confidence_interval.high, abs=0.12 * se)


def test_stats_d_z_matches_scipy_paired_t():
    b = [0.1, 0.5, 0.2, 0.9, 0.4, 0.7]
    o = [0.3, 0.4, 0.6, 1.2, 0.5, 0.9]
    c = compare(_paired(b, o), "A", "B", metric="m", higher_is_better=True, n_boot=200)
    assert c.d_z is not None
    assert c.d_z * math.sqrt(len(b)) == pytest.approx(sps.ttest_rel(o, b).statistic, abs=1e-9)


def _brute_force_p(d: list[float]) -> float:
    obs = abs(sum(d))
    hits = sum(
        1
        for signs in itertools.product((1, -1), repeat=len(d))
        if abs(sum(s * x for s, x in zip(signs, d, strict=True))) >= obs - 1e-12
    )
    return hits / 2 ** len(d)


def test_stats_exact_permutation_p_matches_brute_force_and_scipy():
    b = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0]
    o = [1.9, 2.4, 4.1, 4.2, 6.5, 6.1, 8.3]
    d = [x - y for x, y in zip(o, b, strict=True)]
    c = compare(_paired(b, o), "A", "B", metric="m", higher_is_better=True, n_boot=100)
    assert c.p_value == pytest.approx(_brute_force_p(d), abs=1e-9)

    # scipy's paired ("samples") permutation test flips which sample each pair member belongs to, which
    # negates d_i: the same sign-flip null. Its two-sided p is 2*min(one-sided), capped at 1; the null is
    # symmetric here so it equals the |mean| p.
    def stat(x, y, axis):
        return np.mean(x - y, axis=axis)

    ref = sps.permutation_test(
        (np.array(o), np.array(b)),
        stat,
        permutation_type="samples",
        alternative="two-sided",
        n_resamples=np.inf,
        vectorized=True,
    )
    assert c.p_value == pytest.approx(ref.pvalue, abs=1e-9)


def test_stats_monte_carlo_p_uses_plus_one_correction():
    n = 20
    c = compare(
        _paired([0.0] * n, [1.0 + 0.01 * i for i in range(n)]), "A", "B", metric="m", higher_is_better=True, n_boot=500
    )
    # every flip has |mean| <= observed; only the all-plus/all-minus patterns reach it, so (0 + 1) / (500 + 1)
    assert c.p_value == pytest.approx(1 / 501, abs=1e-12)


def test_stats_deterministic_and_order_independent():
    rng = random.Random(3)
    obs_a = _obs("A", {(s, n): [rng.random() for _ in range(3)] for s in range(8) for n in range(2)})
    obs_b = _obs("B", {(s, n): [rng.random() + 0.2 for _ in range(3)] for s in range(8) for n in range(2)})
    obs = obs_a + obs_b + _obs("C", {(s, 0): [rng.random()] for s in range(8)})
    other = list(obs)
    random.Random(9).shuffle(other)
    info = {"m": (True, False)}

    def run(o: list[Observation]) -> str:
        r = compare_all({"m": o}, ["A", "B", "C"], info, n_boot=500, seed=5)
        return json.dumps(r.to_dict(), sort_keys=True)

    assert run(obs) == run(obs)
    assert run(obs) == run(other)
    assert run(obs) != json.dumps(
        compare_all({"m": obs}, ["A", "B", "C"], info, n_boot=500, seed=6).to_dict(), sort_keys=True
    )


def test_stats_dropped_pairs_reported_and_only_complete_pairs_used():
    obs = _obs("A", {(0, 0): [1.0], (1, 0): [2.0], (2, 0): [3.0], (3, 0): [None]}) + _obs(
        "B", {(0, 0): [2.0], (1, 0): [3.0], (4, 0): [9.0], (3, 0): [5.0]}
    )
    c = compare(obs, "A", "B", metric="m", higher_is_better=True, n_boot=100)
    assert c.n_pairs == 2
    assert c.dropped.baseline_only == 1  # seed 2
    assert c.dropped.other_only == 2  # seeds 3 (A is None there) and 4
    assert c.dropped.none_values == 1
    assert c.diff.mean == pytest.approx(1.0, abs=1e-12)
    assert c.arms["A"].mean == pytest.approx(1.5, abs=1e-12)  # same instances for both arms
    assert c.arms["B"].mean == pytest.approx(2.5, abs=1e-12)


def test_stats_verdicts_and_wording_never_overclaim():
    noisy = compare(
        _paired([1, 2, 3, 4, 5], [1.5, 1.0, 4.0, 3.5, 5.5]), "A", "B", metric="m", higher_is_better=True, n_boot=2000
    )
    assert noisy.verdict == "within_noise"
    assert "within noise" in noisy.wording
    assert "better" not in noisy.wording and "worse" not in noisy.wording
    assert noisy.wording.startswith("B vs A on m: ")

    b = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    up = [x + 1 + 0.01 * i for i, x in enumerate(b)]
    assert compare(_paired(b, up), "A", "B", metric="m", higher_is_better=True, n_boot=500).verdict == "better"
    assert compare(_paired(b, up), "A", "B", metric="m", higher_is_better=False, n_boot=500).verdict == "worse"
    assert compare(_paired(b, up), "A", "B", metric="m", higher_is_better=None, n_boot=500).verdict == "higher"
    down = [x - 1 - 0.01 * i for i, x in enumerate(b)]
    assert compare(_paired(b, down), "A", "B", metric="m", higher_is_better=None, n_boot=500).verdict == "lower"
    assert compare(_paired(b, down), "A", "B", metric="m", higher_is_better=False, n_boot=500).verdict == "better"

    one = compare(_paired([1.0], [2.0]), "A", "B", metric="m", higher_is_better=True)
    assert one.verdict == "insufficient_data" and one.n_pairs == 1
    assert one.diff.ci_low is None and one.diff.ci_high is None and one.p_value is None
    assert "better" not in one.wording


def test_stats_risk_difference_for_binary_metric():
    obs = _obs("A", {(0, 0): [1, 0], (1, 0): [0, 0], (2, 0): [1, 1], (3, 0): [0, 1]}) + _obs(
        "B", {(0, 0): [1, 1], (1, 0): [1, 0], (2, 0): [1, 1], (3, 0): [1, 1]}
    )
    c = compare(obs, "A", "B", metric="pass", higher_is_better=True, binary=True, n_boot=500)
    # pass rates: A = 0.5, 0, 1, 0.5 (mean 0.5); B = 1, 0.5, 1, 1 (mean 0.875); risk difference 0.375
    assert c.risk_difference is not None
    assert c.risk_difference.mean == pytest.approx(0.375, abs=1e-12)
    assert c.risk_difference.ci_low == c.diff.ci_low and c.risk_difference.ci_high == c.diff.ci_high


def test_stats_holm_known_example():
    # p = [0.01, 0.04, 0.03, 0.005], m = 4. Sorted: 0.005*4 = 0.02; 0.01*3 = 0.03; 0.03*2 = 0.06; 0.04*1 = 0.04
    # -> raised to the running max 0.06.
    assert holm_adjust([0.01, 0.04, 0.03, 0.005]) == pytest.approx([0.03, 0.06, 0.06, 0.02], abs=1e-12)
    assert holm_adjust([0.6, 0.9]) == pytest.approx([1.0, 1.0])


def test_stats_compare_all_counts_and_adjusts():
    b = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    obs = _paired(b, [x + 1 + 0.1 * i for i, x in enumerate(b)])
    obs += _obs("C", {(i, 0): [x] for i, x in enumerate(b)})
    r = compare_all({"m": obs, "n": obs}, ["A", "B", "C"], {"m": (True, False), "n": (None, False)}, n_boot=300)
    assert r.n_comparisons == 4
    assert all(c.p_adjusted is not None and c.p_adjusted >= (c.p_value or 0) for c in r.comparisons)
    # per-comparison seeds differ and do not depend on comparison order
    assert len({c.boot_seed for c in r.comparisons}) == 4
    r2 = compare_all({"n": obs, "m": obs}, ["A", "B", "C"], {"m": (True, False), "n": (None, False)}, n_boot=300)
    by = {(c.metric, c.other): c.diff for c in r.comparisons}
    assert all(by[(c.metric, c.other)] == c.diff for c in r2.comparisons)


def test_stats_zero_variance_differences():
    same = compare(_paired([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]), "A", "B", metric="m", higher_is_better=True, n_boot=100)
    assert same.d_z == 0.0 and same.zero_variance and same.verdict == "within_noise" and same.p_value == 1.0
    shifted = compare(
        _paired([1.0, 2.0, 3.0], [2.0, 3.0, 4.0]), "A", "B", metric="m", higher_is_better=True, n_boot=100
    )
    assert shifted.d_z is None and shifted.zero_variance and shifted.verdict == "within_noise"
    down = compare(_paired([1.0, 2.0, 3.0], [0.0, 1.0, 2.0]), "A", "B", metric="m", higher_is_better=True, n_boot=100)
    assert down.d_z is None and down.zero_variance and down.verdict == "within_noise"


def test_stats_all_values_none():
    obs = _obs("A", {(0, 0): [None], (1, 0): [None]}) + _obs("B", {(0, 0): [None], (1, 0): [None]})
    c = compare(obs, "A", "B", metric="m", higher_is_better=True, n_boot=100)
    assert c.n_pairs == 0 and c.verdict == "insufficient_data"
    assert c.dropped.none_values == 4
    assert c.arms["A"].mean is None and c.diff.mean is None and c.d_z is None
    json.dumps(c.to_dict())


def test_stats_zero_variance_report_is_valid_json():
    b = [1.0, 2.0, 3.0]
    obs = _paired(b, [x + 1 for x in b])
    r = compare_all({"m": obs}, ["A", "B"], {"m": (True, False)}, n_boot=100)
    json.dumps(r.to_dict(), allow_nan=False)
    assert r.comparisons[0].d_z is None and r.comparisons[0].zero_variance
    assert not compare(HAND, "A", "B", metric="m", higher_is_better=True, n_boot=100).zero_variance


def test_stats_single_compare_interval_and_test_disagree():
    # n = 3, constant shift: CI is [1, 1] (excludes 0) but the smallest possible exact p is 2/8 = 0.25 > 0.05.
    c = compare(_paired([1.0, 2.0, 3.0], [2.0, 3.0, 4.0]), "A", "B", metric="m", higher_is_better=True, n_boot=100)
    assert c.diff.ci_low is not None and c.diff.ci_low > 0
    assert c.p_value == pytest.approx(0.25)
    assert c.verdict == "within_noise" and c.verdict_reason == "interval_and_test_disagree"
    assert "better" not in c.wording and "worse" not in c.wording
    clear = compare(
        _paired(list(range(8)), [x + 1.0 + 0.01 * x for x in range(8)]),
        "A",
        "B",
        metric="m",
        higher_is_better=True,
        n_boot=300,
    )
    assert clear.verdict == "better" and clear.verdict_reason is None
    assert compare(HAND, "A", "B", metric="m", higher_is_better=True, n_boot=100).verdict_reason in (
        "interval_covers_zero",
        "interval_and_test_disagree",
    )


def test_stats_compare_all_verdict_respects_correction():
    base = [float(i) for i in range(8)]
    strong = [x + 1.0 + 0.01 * x for x in base]  # all d > 0: exact p = 2/256
    obs: list[Observation] = _obs("A", {(i, 0): [x] for i, x in enumerate(base)})
    obs += _obs("B", {(i, 0): [x] for i, x in enumerate(strong)})
    # five filler arms with a one-sided shift whose p lands just under 0.05 unadjusted
    weak = [0.5, 0.4, 0.45, 0.6, -0.1, 0.55, 0.5, 0.35]  # 7 of 8 positive
    for k in range(5):
        obs += _obs(f"W{k}", {(i, 0): [base[i] + w] for i, w in enumerate(weak)})
    arms = ["A", "B"] + [f"W{k}" for k in range(5)]
    r = compare_all({"m": obs}, arms, {"m": (True, False)}, n_boot=500)
    by = {c.other: c for c in r.comparisons}
    assert by["B"].verdict == "better" and by["B"].verdict_reason is None
    w = by["W0"]
    assert w.diff.ci_low is not None and w.diff.ci_low > 0  # unadjusted interval excludes 0
    assert w.p_value is not None and w.p_adjusted is not None
    assert w.p_value <= 0.05 < w.p_adjusted
    assert w.verdict == "within_noise" and w.verdict_reason == "not_significant_after_correction"
    assert "within noise after correction for 6 comparisons" in w.wording
    assert "better" not in w.wording and "worse" not in w.wording


def test_stats_input_validation():
    obs = _paired([1.0, 2.0, 3.0], [2.0, 3.0, 4.0])
    for bad in (0, -5):
        with pytest.raises(ValueError, match="n_boot"):
            compare(obs, "A", "B", metric="m", higher_is_better=True, n_boot=bad)
    for bad_ci in (0.0, 1.0, 1.5, -0.1):
        with pytest.raises(ValueError, match="ci"):
            compare(obs, "A", "B", metric="m", higher_is_better=True, ci=bad_ci)
        with pytest.raises(ValueError, match="ci"):
            compare_all({"m": obs}, ["A", "B"], {"m": (True, False)}, ci=bad_ci)
    with pytest.raises(ValueError, match="binary"):
        compare(_paired([1.0, 0.0], [0.5, 1.0]), "A", "B", metric="m", higher_is_better=True, binary=True)
    compare(_paired([1.0, 0.0], [0.0, 1.0]), "A", "B", metric="m", higher_is_better=True, binary=True, n_boot=10)


def test_compare_all_wording_mentions_correction_only_when_correction_decided_it():
    base = [float(i) for i in range(8)]
    obs = _obs("A", {(i, 0): [x] for i, x in enumerate(base)}) + _obs("B", {(i, 0): [x] for i, x in enumerate(base)})
    obs += _obs("C", {(i, 0): [x + 1.0] for i, x in enumerate(base)})
    r = compare_all({"m": obs}, ["A", "B", "C"], {"m": (True, False)}, n_boot=200)
    same = next(c for c in r.comparisons if c.other == "B")
    assert same.verdict_reason == "interval_covers_zero" and "correction" not in same.wording
    assert "within noise" in same.wording
