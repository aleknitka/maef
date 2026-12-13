"""Power and sample-size planning: variance components, recommendations, MDE and the unreliable warning."""

# ruff: noqa: S311  # the seeded simulation in the tests is not a security use of random

import math
import random
from statistics import mean

import pytest

from maef_api.experiments import power
from maef_api.experiments.stats import Observation


def _pilot(between=1.0, within=0.5, seeds=8, noise=2, repeats=3, arms=2, cost=None):
    """Synthetic observations from known variance components: one between-instance draw per (arm, seed, noise)."""
    rng = random.Random(7)
    obs = []
    for arm in ("a", "b")[:arms]:
        for seed in range(seeds):
            for n in range(noise):
                instance = rng.gauss(0, between)
                obs += [Observation(arm, seed, n, r, instance + rng.gauss(0, within)) for r in range(repeats)]
    return power.variance_components(obs, cost_per_run=cost)


def test_variance_components_recover_the_simulation():
    c = _pilot(seeds=20)
    assert c.within == pytest.approx(0.5, rel=0.25)
    assert c.between == pytest.approx(1.0, rel=0.35)
    assert (c.seeds, c.noise_levels, c.instances, c.arms) == (20, 2, 80, 2)


def test_few_seeds_warns_and_suggests_a_pilot():
    result = power.plan(_pilot(seeds=3, noise=1, repeats=2), 0.1)
    assert result["reliable"] is False
    assert "at least 5 seeds" in result["warning"]


def test_recommendations_reach_the_target_power():
    c = _pilot(seeds=20, cost=0.01)
    result = power.plan(c, 0.2)
    assert result["recommendations"]
    for r in result["recommendations"]:
        assert r["power"] >= 0.8
        assert r["instances"] >= power.MIN_INSTANCES
        assert r["runs"] == c.arms * r["instances"] * r["repeats"]
        assert r["cost_usd"] == pytest.approx(r["runs"] * 0.01, abs=1e-3)
    assert [r["runs"] for r in result["recommendations"]] == sorted(r["runs"] for r in result["recommendations"])


def test_power_matches_a_simulated_sign_flip():
    within, repeats, instances, effect, alpha = 1.0, 3, 12, 0.5, 0.05
    predicted = power.paired_power(instances, repeats, within, effect, alpha)
    rng = random.Random(11)
    hits = trials = 0
    for _ in range(300):
        diffs = [effect + rng.gauss(0, math.sqrt(2) * within / math.sqrt(repeats)) for _ in range(instances)]
        observed, sims, extreme = abs(mean(diffs)), 400, 0
        for _ in range(sims):
            if abs(mean(d if rng.random() < 0.5 else -d for d in diffs)) >= observed - 1e-12:
                extreme += 1
        trials += 1
        hits += extreme / (sims + 1) <= alpha
    assert hits / trials == pytest.approx(predicted, abs=0.12)


def test_mde_reaches_the_target_power():
    c = _pilot(seeds=20)
    mde = power.minimum_detectable_effect(c, instances=15, repeats=2)
    assert mde is not None
    assert power.paired_power(15, 2, c.within, mde) == pytest.approx(0.8, abs=0.01)


def test_pilot_reads_the_latest_attempts_and_the_reported_cost():
    from types import SimpleNamespace as NS

    slots = [
        NS(arm="a", seed=0, noise=0, repeat=1, attempt=1, run_id="old"),  # superseded attempt
        NS(arm="a", seed=0, noise=0, repeat=1, attempt=2, run_id="new"),
        NS(arm="b", seed=0, noise=0, repeat=1, attempt=1, run_id="b1"),
        NS(arm="b", seed=1, noise=0, repeat=1, attempt=1, run_id=None),  # never ran
    ]
    scores = {("new", "m"): {"value": 1.0}, ("b1", "m"): {"value": 0.5}, ("old", "m"): {"value": 0.0}}
    ledger = NS(
        experiment_slots=lambda _id: slots,
        scores_for_runs=lambda run_ids, metrics: {
            k: v for k, v in scores.items() if k[0] in run_ids and k[1] in metrics
        },
        experiment_spend=lambda _id: NS(spent_usd=0.3, reported_runs=3),
    )
    observations, cost = power.pilot(ledger, "e", ["m", "other"])
    assert [(o.arm, o.seed, o.value) for o in observations["m"]] == [("a", 0, 1.0), ("b", 0, 0.5)]
    assert observations["other"] == []
    assert cost == pytest.approx(0.1)
