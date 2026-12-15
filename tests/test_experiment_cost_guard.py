"""Experiment cost guard (phase 3.4): prices on profiles, the estimator, spend in the ledger and the ceiling."""

import json
from datetime import date
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from maef_api.adapters.base import ModelResponse
from maef_api.cli import EXIT_OK, EXIT_USAGE
from maef_api.cli import main as cli_main
from maef_api.experiments import ExperimentSpec, inspect_spec, project_definitions
from maef_api.experiments.cost import (
    MIN_HISTORY,
    confirm_estimate,
    cost_of,
    estimate,
    price_kind,
    render,
)
from maef_api.experiments.run import SchedulerError
from maef_api.ledger import Ledger
from maef_api.models import ModelEndpointProfile, Pricing
from test_experiment_scheduler import Env
from test_experiment_spec import BASE, make_project
from test_experiment_store import admit, create, key
from test_run_execution import profile as model_profile

PRICING = {
    "input_usd_per_mtok": 10.0,
    "output_usd_per_mtok": 20.0,
    "source": "https://example.test/p",
    "as_of": "2026-12-13",
}


def priced(**over) -> ModelEndpointProfile:
    return model_profile().model_copy(update={"pricing": Pricing.model_validate({**PRICING, **over})})


# --- pricing on profiles ---


def test_cost_guard_price_kind():
    base = model_profile()
    assert price_kind(base) == "unknown"
    assert price_kind(priced()) == "priced"
    assert price_kind(base.model_copy(update={"credential_ref": "none:local"})) == "free"
    assert price_kind(priced(input_usd_per_mtok=0, output_usd_per_mtok=0)) == "free"
    assert price_kind(priced(input_usd_per_mtok=0, output_usd_per_mtok=0, cache_read_usd_per_mtok=0.1)) == "priced"
    # a local endpoint is free even with a price written down
    assert price_kind(priced().model_copy(update={"credential_ref": "none:local"})) == "free"


def test_cost_guard_pricing_is_validated():
    with pytest.raises(ValidationError):
        Pricing.model_validate({**PRICING, "input_usd_per_mtok": -1})
    with pytest.raises(ValidationError):
        Pricing.model_validate({**PRICING, "source": ""})
    with pytest.raises(ValidationError):
        Pricing.model_validate({**PRICING, "surprise": 1})
    assert Pricing.model_validate(PRICING).as_of == date(2026, 12, 13)


def test_cost_guard_cost_of_arithmetic():
    p = Pricing.model_validate(PRICING)
    assert cost_of({"input": 1_000_000, "output": 500_000}, p) == pytest.approx(10 + 10)
    assert cost_of({}, p) == 0.0
    assert cost_of({"input": 5}, None) == 0.0


def test_cost_guard_cost_of_cache_parts_are_not_double_counted():
    # input_tokens already includes the cache parts: 1M input = 600k plain + 300k read + 100k written
    tokens = {"input": 1_000_000, "output": 0, "cache_read": 300_000, "cache_write": 100_000}
    unset = Pricing.model_validate(PRICING)
    assert cost_of(tokens, unset) == pytest.approx(10.0)  # cache parts at the input price
    cached = Pricing.model_validate({**PRICING, "cache_read_usd_per_mtok": 1.0, "cache_write_usd_per_mtok": 12.5})
    assert cost_of(tokens, cached) == pytest.approx(0.6 * 10 + 0.3 * 1.0 + 0.1 * 12.5)
    only_read = Pricing.model_validate({**PRICING, "cache_read_usd_per_mtok": 1.0})
    assert cost_of(tokens, only_read) == pytest.approx(0.6 * 10 + 0.3 * 1.0 + 0.1 * 10)


def test_cost_guard_example_profiles_load():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "examples" / "model-profiles"
    loaded = {p.stem: ModelEndpointProfile.model_validate(yaml.safe_load(p.read_text())) for p in root.glob("*.yaml")}
    assert price_kind(loaded["openrouter"]) == "free"
    assert price_kind(loaded["ollama"]) == "free"
    assert price_kind(loaded["openrouter-inkling"]) == "unknown"  # the paid price is a commented-out example


# --- the estimator ---


@pytest.fixture
def project(tmp_path):
    return make_project(tmp_path)


def resolve(project, profile_extra="", credential=None):
    """The project's spec resolved, with every profile rewritten to carry `profile_extra`."""
    from test_api import PROFILE

    text = PROFILE.format(id="local-default", extra=profile_extra)
    if credential:
        text = text.replace("aws:default-chain", credential)
    (project / "model-profiles" / "local-default.yaml").write_text(text)
    defs = project_definitions(project)
    result = inspect_spec(BASE, defs)
    assert result.ok, result.errors
    profiles = {a.name: defs.resolve(a.agent_ref).profile for a in result.arms}
    return result.spec, result.arms, profiles


PRICE_YAML = "pricing: {input_usd_per_mtok: 3, output_usd_per_mtok: 15, source: test, as_of: 2026-12-13}\n"


def test_cost_guard_worst_case_without_history(project):
    spec, arms, profiles = resolve(project, PRICE_YAML)
    est = estimate(spec, arms, profiles, None)
    assert [e.basis for e in est.arms] == ["worst_case", "worst_case"]
    runs = 5 * 3 * 3
    reserve = arms[0].budget.max_tokens  # the agent's budget caps the bound
    first = est.arms[0]
    assert first.runs == runs
    assert first.usd_per_run == pytest.approx(reserve * 15 / 1e6)  # all tokens at the dearer (output) price
    assert first.usd == pytest.approx(first.usd_per_run * runs)
    assert sum(first.tokens_per_run.values()) == reserve
    assert est.total_usd == pytest.approx(sum(e.usd for e in est.arms))
    assert any("upper bound" in n for n in est.notes)


def test_cost_guard_history_after_three_finished_runs(project):
    spec, arms, profiles = resolve(project, PRICE_YAML)
    seen = []

    def lookup(definition_digest, profile_digest):
        seen.append((definition_digest, profile_digest))
        return [{"input_tokens": 1000, "output_tokens": 200}, {"input_tokens": 3000, "output_tokens": 400}] * 2

    est = estimate(spec, arms, profiles, lookup)
    assert seen == [(a.definition_digest, a.profile_digest) for a in arms]
    first = est.arms[0]
    assert first.basis == "history"
    assert first.tokens_per_run == {"input": 2000, "output": 300}
    assert first.usd_per_run == pytest.approx((2000 * 3 + 300 * 15) / 1e6)

    few = estimate(spec, arms, profiles, lambda *_: [{"input_tokens": 1, "output_tokens": 1}] * (MIN_HISTORY - 1))
    assert {e.basis for e in few.arms} == {"worst_case"}


def test_cost_guard_free_and_unknown_arms(project):
    spec, arms, profiles = resolve(project, credential="none:local")
    est = estimate(spec, arms, profiles, None)
    assert [e.basis for e in est.arms] == ["free", "free"]
    assert est.total_usd == 0.0
    text = render(est)
    assert text.count("free (local model): $0") == 2 and "priced at $0" not in text

    # a remote model priced at zero (openrouter :free) is not a local model
    spec, arms, profiles = resolve(
        project, "pricing: {input_usd_per_mtok: 0, output_usd_per_mtok: 0, source: test, as_of: 2026-12-13}\n"
    )
    est = estimate(spec, arms, profiles, None)
    assert [e.basis for e in est.arms] == ["free", "free"]
    text = render(est)
    assert text.count("free (priced at $0): $0") == 2 and "local model" not in text

    spec, arms, profiles = resolve(project)  # no pricing anywhere
    est = estimate(spec, arms, profiles, None)
    assert [e.basis for e in est.arms] == ["unknown", "unknown"]
    assert est.total_usd is None
    assert est.arms[0].usd is None and est.arms[0].tokens_per_run is None
    assert "total: unknown" in render(est)
    assert any("no pricing" in n for n in est.notes)


def test_cost_guard_one_unknown_arm_makes_the_total_unknown(project):
    spec, arms, profiles = resolve(project, PRICE_YAML)
    profiles["without-skill"] = model_profile()
    est = estimate(spec, arms, profiles, None)
    assert [e.basis for e in est.arms] == ["worst_case", "unknown"]
    assert est.total_usd is None


def test_cost_guard_render_names_the_basis_per_arm(project):
    spec, arms, profiles = resolve(project, PRICE_YAML)
    text = render(estimate(spec, arms, profiles, None))
    assert text.count("basis: worst_case") == 2
    assert "with-skill: 45 runs" in text and "total: $" in text
    history = render(estimate(spec, arms, profiles, lambda *_: [{"input_tokens": 10, "output_tokens": 5}] * 3))
    assert history.count("basis: history") == 2


def test_cost_guard_confirm_estimate(project, capsys):
    spec, arms, profiles = resolve(project, PRICE_YAML)
    est = estimate(spec, arms, profiles, None)

    def refuse(prompt):
        raise AssertionError("must not ask")

    assert confirm_estimate(est, yes=True, input_fn=refuse) is True
    assert capsys.readouterr().out == ""

    prompts = []
    for answer, expected in (("y", True), ("Y", True), ("n", False), ("", False)):
        assert confirm_estimate(est, yes=False, input_fn=lambda p, a=answer: prompts.append(p) or a) is expected
    assert "Proceed? [y/N]" in prompts[0]
    assert "estimated cost" in capsys.readouterr().out


# --- the ledger: spend and ceiling, both backends ---


@pytest.fixture
def store(ledger_target):
    s = Ledger(ledger_target("spend.db"))
    s.ensure_account("default", 10_000_000)
    return s


def usage(store, run_id, **payload):
    store.append(
        run_id,
        "usage.recorded",
        {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0} | payload,
    )


def test_cost_guard_ledger_spend_prices_tokens_in_the_caller(store):
    exp = create(store)
    run_a = admit(store, key(exp, "a"))
    usage(store, run_a, input_tokens=100, output_tokens=10, cache_read_tokens=40)
    usage(store, run_a, input_tokens=50, output_tokens=5)
    store.settle(run_a, tokens_used=165, status="succeeded", terminal_reason="completed")
    run_b = admit(store, key(exp, "b", seed=2), variant="tight")  # still unsettled

    seen = []

    def price(arm, tokens):
        seen.append((arm, tokens))
        return 1.5

    spend = store.experiment_spend(exp, price)
    assert dict(seen)["a"] == {"input": 150, "output": 15, "cache_read": 40, "cache_write": 0}
    assert len(seen) == 2
    assert spend.spent_usd == pytest.approx(3.0)
    reserve_b = store.get(run_b).reserved_tokens
    assert spend.reserved_tokens_in_flight == reserve_b > 0
    assert spend.reserved_by_arm == {"b": reserve_b}
    assert spend.tokens_by_arm["a"] == {"input": 150, "output": 15, "cache_read": 40, "cache_write": 0}
    assert store.experiment_spend(exp).spent_usd == 0.0  # no price callback, no reported cost


def test_cost_guard_reported_cost_beats_tokens_times_price(store):
    exp = create(store)
    reported = admit(store, key(exp, "a"))
    usage(store, reported, input_tokens=100, output_tokens=10, cost_usd=0.25)
    usage(
        store, reported, input_tokens=100, output_tokens=10
    )  # one event without a cost: the run still counts as reported
    usage(store, reported, input_tokens=100, output_tokens=10, cost_usd=0.5)
    unreported = admit(store, key(exp, "b"), variant="tight")
    usage(store, unreported, input_tokens=100, output_tokens=10)
    spend = store.experiment_spend(exp, lambda arm, tokens: 100.0 if arm == "b" else 999.0)
    assert spend.spent_usd == pytest.approx(0.75 + 100.0)
    assert spend.reported_runs == 1


def test_cost_guard_spend_counts_every_attempt_and_settled_runs_are_not_in_flight(store):
    exp = create(store)
    lost = admit(store, key(exp, "a"))
    usage(store, lost, input_tokens=10, output_tokens=1)
    store.settle(lost, tokens_used=0, status="failed", terminal_reason="worker_lost")
    store.add_attempt(key(exp, "a"))
    again = admit(store, key(exp, "a"))
    usage(store, again, input_tokens=10, output_tokens=1)
    store.settle(again, tokens_used=11, status="succeeded", terminal_reason="completed")
    spend = store.experiment_spend(exp, lambda arm, tokens: tokens["input"] / 10)
    assert spend.spent_usd == pytest.approx(2.0)
    assert spend.reserved_tokens_in_flight == 0 and spend.reserved_by_arm == {}


def test_cost_guard_set_ceiling(store):
    exp = create(store)
    assert store.get_experiment(exp).ceiling_usd == 5.0
    store.set_ceiling(exp, 12.5)
    assert store.get_experiment(exp).ceiling_usd == 12.5
    store.set_ceiling(exp, None)
    assert store.get_experiment(exp).ceiling_usd is None
    with pytest.raises(ValueError):
        store.set_ceiling(exp, 0)
    from maef_api.ledger import UnknownExperiment

    with pytest.raises(UnknownExperiment):
        store.set_ceiling("nope", 1.0)
    with pytest.raises(UnknownExperiment):
        store.experiment_spend("nope")


def test_cost_guard_token_history(store):
    runs = []
    for seed in (1, 2, 3, 4):
        run = admit(store)  # history looks at digests, not slots
        usage(store, run, input_tokens=100 * seed, output_tokens=10 * seed)
        runs.append(run)
    store.settle(runs[0], tokens_used=110, status="succeeded", terminal_reason="completed")
    store.settle(runs[1], tokens_used=220, status="failed", terminal_reason="turns_exhausted")
    store.settle(runs[2], tokens_used=0, status="failed", terminal_reason="worker_lost")  # infrastructure: left out
    # runs[3] is still live: left out
    from test_ledger import definition

    pin = definition()
    digests = (pin.definition_digest, pin.profile_digest)  # what the shared definition() pins
    history = store.token_history(*digests)
    assert sorted(h["input_tokens"] for h in history) == [100, 200]
    assert store.token_history("other", pin.profile_digest) == []
    assert len(store.token_history(*digests, limit=1)) == 1


# --- the guard in the scheduler ---


def price_env(env: Env, **pricing) -> None:
    inner = env.runs.definitions

    def resolve(ref, *args, **kw):
        pinned = inner.resolve(ref, *args, **kw)
        profile = pinned.profile.model_copy(update={"pricing": Pricing.model_validate({**PRICING, **pricing})})
        return pinned.model_copy(update={"profile": profile})

    env.runs.definitions = SimpleNamespace(agents=inner.agents, resolve=resolve, repo_root=inner.repo_root)


class CostlyAdapter:
    """Every call answers in 12 tokens and reports `cost_usd`."""

    def __init__(self, cost_usd: float | None):
        self.cost_usd, self.calls = cost_usd, 0

    def converse(self, **kwargs):
        self.calls += 1
        return ModelResponse(
            text="answer",
            tool_calls=(),
            stop_reason="end_turn",
            input_tokens=7,
            output_tokens=5,
            cost_usd=self.cost_usd,
        )


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# One run reserves 100_000 tokens: at $10 per million tokens that is a worst case of $1.00. Each run reports $1.00.
def guarded(env, ceiling, cost=1.0, **pricing):
    price_env(env, **({"input_usd_per_mtok": 10.0, "output_usd_per_mtok": 10.0} | pricing))
    env.adapter = CostlyAdapter(cost)
    return env.experiment(ceiling_usd=ceiling)


def test_cost_guard_stops_at_the_ceiling_and_resumes_only_when_it_is_raised(env):
    exp = guarded(env, 2.5)
    events = []
    scheduler = env.scheduler(exp, on_progress=events.append)
    result = scheduler.run()
    assert (result.status, result.stop_reason) == ("stopped", "ceiling")
    assert env.adapter.calls == 2  # $1 + $1 spent; a third run's worst case would pass $2.5
    assert result.spent_usd == pytest.approx(2.0)
    assert result.spent_usd <= 2.5 + 1.0  # never more than the ceiling plus one run's worst case
    assert result.outcomes["succeeded"] == 2 and result.outcomes["planned"] == 6
    stopped = [e for e in events if e.event == "stopped"]
    assert len(stopped) == 1 and stopped[0].reason == "ceiling"
    record = env.ledger.get_experiment(exp)
    assert (record.status, record.stop_reason) == ("stopped", "ceiling")

    # the same ceiling stops it again at once, submitting nothing
    events.clear()
    again = env.scheduler(exp, on_progress=events.append).run()
    assert (again.status, again.stop_reason) == ("stopped", "ceiling")
    assert env.adapter.calls == 2
    assert "submitted" not in [e.event for e in events] and events[-1].event == "stopped"

    env.backend.set_ceiling(exp, 100.0)
    last = env.scheduler(exp).run()
    assert (last.status, last.stop_reason) == ("finished", None)
    assert env.adapter.calls == 8
    assert last.spent_usd == pytest.approx(8.0)


def test_cost_guard_in_flight_runs_finish_when_it_stops(env):
    exp = guarded(env, 2.5)
    result = env.scheduler(exp, concurrency=3).run()
    # two runs fit ($1 reserved each); the third would make $3 of worst case
    assert (result.status, result.stop_reason) == ("stopped", "ceiling")
    assert result.outcomes["in_flight"] == 2 and result.outcomes["planned"] == 6
    assert env.adapter.calls == 0
    assert env.drain() == 2  # the submitted runs are not cancelled; a worker finishes them
    assert env.adapter.calls == 2
    spend = env.backend.spend(exp)
    assert spend.spent_usd == pytest.approx(2.0) and spend.reserved_tokens_in_flight == 0


def test_cost_guard_prefers_the_reported_cost(env):
    # tokens x price would be (7 + 5) x $10 per million = $0.00012 a run; the provider says $1
    exp = guarded(env, 100.0)
    assert env.scheduler(exp).run().spent_usd == pytest.approx(8.0)
    # no report: the arithmetic stands
    other = env.experiment(ceiling_usd=100.0)
    env.adapter = CostlyAdapter(None)
    assert env.scheduler(other).run().spent_usd == pytest.approx(8 * 12 * 10 / 1e6)


def test_cost_guard_free_arms_count_as_zero(env):
    exp = guarded(env, 0.01, cost=None, input_usd_per_mtok=0.0, output_usd_per_mtok=0.0)
    result = env.scheduler(exp).run()
    # a free arm's reservation is worth $0, so a tiny ceiling holds nothing back
    assert (result.status, result.spent_usd, env.adapter.calls) == ("finished", 0.0, 8)


def test_cost_guard_unknown_price_with_a_ceiling_is_refused_before_anything_happens(env):
    exp = env.experiment(ceiling_usd=5.0)  # the test profile carries no pricing
    with pytest.raises(SchedulerError) as caught:
        env.scheduler(exp).run()
    assert caught.value.code == "price_unknown"
    assert env.ledger.get_experiment(exp).status == "planned"
    assert env.adapter.calls == 0


def test_cost_guard_unknown_price_without_a_ceiling_runs(env):
    exp = env.experiment()
    result = env.scheduler(exp).run()
    assert result.status == "finished" and result.spent_usd == 0.0
    assert env.adapter.calls == 8


def test_cost_guard_no_ceiling_no_guard(env):
    exp = guarded(env, None)
    assert env.scheduler(exp).run().status == "finished"


# --- CLI ---


@pytest.fixture
def cli_spec(tmp_path, monkeypatch):
    root = make_project(tmp_path)
    from test_api import PROFILE

    (root / "model-profiles" / "local-default.yaml").write_text(PROFILE.format(id="local-default", extra=PRICE_YAML))
    monkeypatch.setenv("MAEF_HOME", str(root))
    monkeypatch.delenv("MAEF_DB", raising=False)
    path = root / "experiments" / "x.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(BASE, sort_keys=False))
    return path


def test_cost_guard_cli_estimate_text(cli_spec, capsys):
    assert cli_main(["experiment", "estimate", str(cli_spec)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "estimated cost:" in out and out.count("basis: worst_case") == 2 and "total: $" in out


def test_cost_guard_cli_estimate_json(cli_spec, capsys):
    assert cli_main(["experiment", "estimate", str(cli_spec), "--json"]) == EXIT_OK
    value = json.loads(capsys.readouterr().out)
    assert [a["arm"] for a in value["arms"]] == ["with-skill", "without-skill"]
    assert value["arms"][0]["basis"] == "worst_case" and value["arms"][0]["runs"] == 45
    assert value["total_usd"] == pytest.approx(sum(a["usd"] for a in value["arms"]))


def test_cost_guard_cli_estimate_uses_local_history(cli_spec, capsys, monkeypatch, tmp_path):
    db = tmp_path / "history.db"
    ledger = Ledger(db)
    ledger.ensure_account("default", 10_000_000)
    monkeypatch.setenv("MAEF_DB", str(db))
    spec = ExperimentSpec.model_validate(BASE)
    result = inspect_spec(spec, project_definitions(cli_spec.parents[1]))
    arm = result.arms[0]
    from test_ledger import definition

    for i in range(MIN_HISTORY):
        pinned = definition().model_copy(
            update={"definition_digest": arm.definition_digest, "profile_digest": arm.profile_digest}
        )
        run = ledger.admit(pinned, arm.budget, prompt_bytes=10, instruction=f"q{i}")
        usage(ledger, run, input_tokens=1000, output_tokens=100)
        ledger.settle(run, tokens_used=1100, status="succeeded", terminal_reason="completed")
    assert cli_main(["experiment", "estimate", str(cli_spec), "--json"]) == EXIT_OK
    value = json.loads(capsys.readouterr().out)
    assert [a["basis"] for a in value["arms"]] == ["history", "worst_case"]
    assert value["arms"][0]["tokens_per_run"] == {"input": 1000, "output": 100}


def test_cost_guard_cli_estimate_invalid_spec_exits_2(cli_spec, capsys):
    cli_spec.write_text(yaml.safe_dump({**BASE, "repeats": 0}, sort_keys=False))
    assert cli_main(["experiment", "estimate", str(cli_spec)]) == EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_cost_guard_estimate_prices_an_override_arm_by_its_effective_profile(project):
    resolve(project, PRICE_YAML)  # writes the project's base profile
    from test_api import PROFILE

    pricey = "pricing: {input_usd_per_mtok: 30, output_usd_per_mtok: 60, source: test, as_of: 2026-12-13}\n"
    (project / "model-profiles" / "pricey.yaml").write_text(PROFILE.format(id="pricey", extra=pricey))
    defs = project_definitions(project)
    data = {**BASE, "fixed": [], "arms": {**BASE["arms"], "with-skill": {**BASE["arms"]["with-skill"]}}}
    data["arms"]["with-skill"]["overrides"] = {"runtime": {"model_profile": "pricey"}}
    result = inspect_spec(data, defs)
    assert result.ok, result.errors
    profiles = {
        a.name: defs.resolve(a.agent_ref, overrides=result.spec.arms[a.name].overrides).profile for a in result.arms
    }
    assert [profiles[a.name].id for a in result.arms] == ["pricey", "local-default"]
    est = estimate(result.spec, result.arms, profiles, None)
    assert [e.basis for e in est.arms] == ["worst_case", "worst_case"]
    assert est.arms[0].usd_per_run == pytest.approx(est.arms[1].usd_per_run * 4)  # dearest price 60 against 15
    assert est.total_usd is not None
    assert not any("overrides" in n for n in est.notes)
