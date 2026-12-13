"""Held-out seed splits (maef#450): the hash rule, spec planning, the test-split guard and audit, the report."""

import hashlib

import pytest
from pydantic import ValidationError

from maef_api.experiments import ExperimentSpec, plan_runs
from maef_api.experiments import report as rep
from maef_api.experiments import splits as sp
from maef_api.models import ExperimentSlot
from test_experiment_report import build, build_experiment
from test_experiment_spec import BASE
from test_experiment_store import ARMS, SPEC_YAML, make_spec


def spec_with(**changes) -> ExperimentSpec:
    return ExperimentSpec.model_validate({**BASE, **changes})


# --- the rule ---


def test_split_rule_is_deterministic_and_matches_the_formula():
    for seed in (0, 1, 17, 12345):
        bucket = int(hashlib.sha256(f"arith:{seed}".encode()).hexdigest(), 16) % 100
        want = "dev" if bucket < 60 else "validation" if bucket < 80 else "test"
        assert sp.split_of("arith", seed) == sp.split_of("arith", seed) == want
    assert [sp.split_of("arith", s) for s in range(50)] != [sp.split_of("bowling", s) for s in range(50)]


def test_split_rule_proportions_are_60_20_20_over_10k_seeds():
    got = sp.counts(sp.split_of("bowling", s) for s in range(10_000))
    assert abs(got["dev"] - 6000) < 300 and abs(got["validation"] - 2000) < 250 and abs(got["test"] - 2000) < 250
    assert sum(got.values()) == 10_000


def test_split_override_wins_over_the_hash_rule():
    seed = next(s for s in range(100) if sp.split_of("bowling", s) == "dev")
    assert sp.split_of("bowling", seed, {"test": [seed]}) == "test"
    assert sp.split_of("bowling", seed, {"test": [seed + 1000]}) == "dev"


# --- the spec ---


def test_split_explicit_disjoint_lists_are_accepted_and_overlapping_ones_refused():
    ok = spec_with(splits={"dev": [1, 2], "validation": [3], "test": [4, 5]})
    assert {p.seed: p.split for p in plan_runs(ok)} == {1: "dev", 2: "dev", 3: "validation", 4: "test", 5: "test"}
    with pytest.raises(ValidationError, match="disjoint"):
        spec_with(splits={"dev": [1, 2], "test": [2, 3]})
    with pytest.raises(ValidationError):
        spec_with(splits={"holdout": [1]})
    with pytest.raises(ValidationError):
        spec_with(split="holdout")


def test_split_unlisted_seeds_use_the_hash_rule_so_every_planned_seed_has_one_split():
    s = spec_with(splits={"dev": [1]})
    got = {p.seed: p.split for p in plan_runs(s)}
    assert got[1] == "dev" and all(got[n] == sp.split_of("bowling", n, {"dev": [1]}) for n in got)
    assert set(got.values()) <= set(sp.SPLIT_NAMES)


def test_split_spec_digest_is_unchanged_without_the_new_fields(store):
    # The digest is over the submitted bytes, so a spec file without the new keys keeps its digest.
    exp = store.create_experiment(
        make_spec(), SPEC_YAML, arms=ARMS, planned=plan_runs(make_spec()), git_rev=None, created_by="t"
    )
    assert store.get_experiment(exp).spec_digest == "8d57835d24f278ba04b2c2e5befa31d7e817eba47f7668b2107428184b3222d7"
    legacy = spec_with()
    assert legacy.split is None and legacy.planned_seeds() == [1, 2, 3, 4, 5]
    assert sorted({p.seed for p in plan_runs(legacy)}) == [1, 2, 3, 4, 5]


def test_split_selection_takes_count_seeds_of_the_selected_split_scanning_up_from_start():
    s = spec_with(split="validation", task={**BASE["task"], "seeds": {"start": 10, "count": 4}})
    seeds = s.planned_seeds()
    assert len(seeds) == 4 and seeds == sorted(seeds) and seeds[0] >= 10
    assert all(sp.split_of("bowling", n) == "validation" for n in seeds)
    skipped = [n for n in range(10, seeds[-1] + 1) if n not in seeds]
    assert all(sp.split_of("bowling", n) != "validation" for n in skipped)
    assert {p.split for p in plan_runs(s)} == {"validation"}


def test_split_selection_filters_an_explicit_seed_list_and_accepts_several_splits():
    task = {**BASE["task"], "seeds": list(range(40))}
    both = spec_with(split=["validation", "test"], task=task)
    assert both.planned_seeds() == [n for n in range(40) if sp.split_of("bowling", n) in ("validation", "test")]
    dev = spec_with(split="dev", task=task)
    assert {p.split for p in plan_runs(dev)} == {"dev"}
    over = spec_with(split="test", splits={"test": [3, 7]}, task=task)
    assert over.planned_seeds() == [3, 7] or set(over.planned_seeds()) >= {3, 7}


def test_split_selection_with_no_seed_in_the_split_is_a_validation_error(defs_for_splits):
    from maef_api.experiments import validate_spec

    data = {
        **BASE,
        "split": "test",
        "task": {**BASE["task"], "seeds": [n for n in range(40) if sp.split_of("bowling", n) == "dev"][:3]},
    }
    assert any(e.path == "split" for e in validate_spec(data, defs_for_splits))


@pytest.fixture
def defs_for_splits(tmp_path):
    from maef_api.experiments import project_definitions
    from test_experiment_spec import make_project

    return project_definitions(make_project(tmp_path))


# --- stored on the slots ---


def test_split_is_stored_on_every_slot(store):
    exp = store.create_experiment(
        make_spec(), SPEC_YAML, arms=ARMS, planned=plan_runs(make_spec()), git_rev=None, created_by="t"
    )
    slots = store.experiment_slots(exp)
    assert {s.seed: s.split for s in slots} == {1: "dev", 2: "test"}  # make_spec lists both seeds
    legacy = make_spec(splits=None, task={"family": "arith", "noise_levels": [0], "seeds": [1, 2, 3, 4, 5]})
    exp2 = store.create_experiment(
        legacy, b"x: 1\n", arms=ARMS, planned=plan_runs(legacy), git_rev=None, created_by="t"
    )
    assert {s.seed: s.split for s in store.experiment_slots(exp2)} == {n: sp.split_of("arith", n) for n in range(1, 6)}


def test_split_test_use_row_audit_row_and_count_are_written_with_the_experiment(store):
    use = {
        "agents": "a,b", "family": "arith", "seed_count": 1, "why": "final check", "acknowledged": True,
        "principal": "me", "client": "c",
    }  # fmt: skip
    kw = {"arms": ARMS, "planned": plan_runs(make_spec()), "git_rev": None, "created_by": "t"}
    exp = store.create_experiment(make_spec(), SPEC_YAML, test_use=use, **kw)
    store.create_experiment(make_spec(), SPEC_YAML, **kw)
    assert store.test_split_uses("a,b", "arith") == (1, 0) and store.test_split_uses("a", "arith") == (0, 0)
    unack = {**use, "why": "", "acknowledged": False}
    exp2 = store.create_experiment(make_spec(), SPEC_YAML, test_use=unack, **kw)
    assert store.test_split_uses("a,b", "arith") == (2, 1)
    rows = [r for r in store.audit_after() if r["target"] == exp2]
    assert len(rows) == 1 and rows[0]["outcome"].startswith("unacknowledged ")
    (row,) = [r for r in store.audit_after() if r["target"] == exp]
    assert row["target"] == exp and "final check" in row["outcome"] and "a,b" in row["outcome"]


# --- the report ---

SPLITS3 = {"dev": [1, 2], "validation": [3], "test": [4]}


def test_split_report_groups_by_split_and_the_headline_excludes_dev(report_store):
    exp = build_experiment(report_store, splits=SPLITS3, split=["dev", "validation", "test"])
    report = build(report_store, exp)
    assert report.headline_scope == "held_out"
    assert list(report.by_split or {}) == ["dev", "validation", "test"]
    assert [part.seeds for part in (report.by_split or {}).values()] == [[1, 2], [3], [4]]
    # headline: seeds 3 and 4 only (2 seeds x 2 noise levels), not the 4 seeds of the whole experiment
    assert all(c.n_pairs == 4 for c in report.comparisons)
    assert all(c.n_pairs == 8 for c in build(report_store, build_experiment(report_store, splits=None)).comparisons)
    text = rep.render_markdown(report)
    assert "(validation and test only)" in text and "## By split" in text and "### dev" in text


def test_split_report_of_a_dev_only_experiment_gives_no_headline_verdict(report_store):
    exp = build_experiment(report_store, splits={"dev": [1, 2, 3, 4]}, split="dev")
    report = build(report_store, exp)
    assert report.headline_scope == "dev_only" and rep.DEV_ONLY_NOTE in report.warnings
    assert all(c.n_pairs == 8 for c in report.comparisons)  # the statistics are still there, as dev statistics
    text = rep.render_markdown(report)
    assert "no headline verdict" in text and "results are dev-only" in text
    assert "better" not in text.split("## By split")[0].split("## Dev comparisons")[1]
    assert set(report.by_split or {}) == {"dev"}


def test_split_report_without_a_split_keeps_the_headline_over_everything(report_store):
    report = build(report_store, build_experiment(report_store, splits=None))
    assert report.headline_scope is None and "headline_scope" not in report.model_dump(mode="json")
    assert all(c.n_pairs == 8 for c in report.comparisons)


def test_split_headline_is_restricted_when_only_splits_is_set(report_store):
    exp = build_experiment(report_store, splits=SPLITS3)  # no `split:`, but explicit lists
    report = build(report_store, exp)
    assert report.headline_scope == "held_out" and all(c.n_pairs == 4 for c in report.comparisons)


# --- the optimiser hook ---


def test_split_optimiser_sees_only_dev_scores():
    def slot(run_id, split):
        return ExperimentSlot(
            arm="a", seed=1, noise=0, repeat=1, attempt=1, split=split, state="submitted", run_id=run_id,
            run_status="succeeded", ending=None,
        )  # fmt: skip

    slots = [slot("r1", "dev"), slot("r2", "validation"), slot("r3", "test"), slot("r4", "dev")]
    seen = sp.scores_visible_to_optimiser(slots, {"r1": 1.0, "r2": 2.0, "r3": 3.0, "r4": 4.0})
    assert seen == {"r1": 1.0, "r4": 4.0}


@pytest.fixture
def report_store(ledger_target):
    from maef_api.ledger import Ledger

    return Ledger(ledger_target("report.db"))


@pytest.fixture
def store(ledger_target):
    from maef_api.ledger import Ledger

    s = Ledger(ledger_target("exp.db"))
    s.ensure_account("default", 10_000_000)
    return s
