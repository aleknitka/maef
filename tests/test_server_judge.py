"""The model judge runs on the API server (B.4c, maef#586): `POST /runs/{id}/judge`, offline on a scripted model."""

import json

import pytest

from maef_api import main
from maef_api.bench.suites import project_suite
from maef_api.client import MaefClientError
from test_experiment_cli import (
    fake,  # noqa: F401  (the project and live API fixture)
)
from test_task_graders_code import Scripted, judge_suite
from test_task_suites import suite_spec

MODEL_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "MAEF_MODEL_API_KEY")
YES = '{"passed": true, "score": 1}'


@pytest.fixture
def judged(fake, monkeypatch):  # noqa: F811
    """A judged suite, an experiment run on it with a scripted server-side judge, and no model key on the client."""
    judge_suite(fake.root)
    fake.api.adapter.text = "yes"
    for key in MODEL_KEYS:
        monkeypatch.delenv(key, raising=False)
    scripted = Scripted([YES] * 20, tokens=(70, 30))
    monkeypatch.setattr(main, "judge_adapter_factory", lambda _profile: scripted)
    code, _out, err = fake.run(spec=suite_spec(fake, seeds=[0, 1]))
    assert code == 0, err
    fake.scripted = scripted
    return fake


def slot_run(api, seed):
    detail = api.client.experiment_get(api.only_experiment())
    return next(s["run_id"] for s in detail["slots"] if s["seed"] == seed)


def refusal(api, run_id, **kw) -> MaefClientError:
    with pytest.raises(MaefClientError) as exc:
        api.client.run_judge(run_id, **kw)
    return exc.value


def scores_of(api, run_id):
    return {s["metric"]: s["value"] for s in api.client.run_scores(run_id)}


def test_experiment_run_is_judged_by_the_server_and_the_grade_is_stored(judged):
    assert judged.graded == []  # no container grader, and nothing was judged on the client
    assert len(judged.scripted.calls) == 4  # two arms x two seeds
    scores = scores_of(judged, slot_run(judged, 0))
    assert scores["judge_tokens_total"] == 100 and scores["hidden_pass_rate"] == 1.0


def test_seed_and_noise_come_from_the_run_not_the_request(judged):
    run_id = slot_run(judged, 1)
    again = Scripted([YES], tokens=(5, 5))
    main.judge_adapter_factory = lambda _p: again
    body = judged.client._call(
        "POST", f"/api/v1/runs/{run_id}/judge?force=true&seed=0&noise=9", {"seed": 0, "noise": 9}
    )
    assert body["grader"] == "bench" and body["result"]["total"] == 1 and body["error"] is None
    (_system, prompt) = again.calls[0]
    suite = project_suite("quiz", judged.root)
    mine, other = (suite.hidden_cases(suite.sample(seed, 0))[0]["case"]["question"] for seed in (1, 0))
    assert mine != other and f'"question": "{mine}"' in prompt and f'"question": "{other}"' not in prompt


def test_the_judge_cost_is_kept_apart_from_the_agents_tokens(judged):
    run_id = slot_run(judged, 0)
    before = scores_of(judged, run_id)
    again = Scripted([YES], tokens=(4000, 1000))
    main.judge_adapter_factory = lambda _p: again
    judged.client.run_judge(run_id, force=True)
    after = scores_of(judged, run_id)
    assert after["judge_tokens_total"] == 5000 != before["judge_tokens_total"]
    assert after["tokens_total"] == before["tokens_total"]


def test_unknown_run_is_404(judged):
    err = refusal(judged, "no-such-run")
    assert (err.status, err.code) == (404, "run_not_found")


def test_unfinished_run_is_run_not_finished(judged):
    run_id = judged.client.submit("tdd-engineer", "stray")["run_id"]  # queued; no worker has taken it
    assert refusal(judged, run_id).code == "run_not_finished"


def test_a_run_that_is_not_on_a_judged_suite_is_not_judged(judged):
    stray = judged.client.submit("tdd-engineer", "stray")["run_id"]
    judged.drain()
    err = refusal(judged, stray)
    assert (err.status, err.code) == (409, "not_judged")


def test_already_graded_unless_forced(judged):
    run_id = slot_run(judged, 0)
    assert (refusal(judged, run_id).status, refusal(judged, run_id).code) == (409, "already_graded")
    assert judged.client.run_judge(run_id, force=True)["grader"] == "bench"


def test_a_changed_suite_is_suite_changed(judged):
    run_id = slot_run(judged, 0)
    (judged.root / "tasks" / "quiz" / "rubric.md").write_text("A different rubric.\n")
    assert refusal(judged, run_id, force=True).code == "suite_changed"


def test_judge_spend_counts_toward_the_ceiling(judged):
    exp = judged.only_experiment()
    run_id = slot_run(judged, 0)
    judged.scripted.cost = 0.25
    main.judge_adapter_factory = lambda _p: judged.scripted
    judged.scripted.replies = [YES] * 5
    judged.client.run_judge(run_id, force=True)
    spend = judged.client.experiment_spend(exp)
    assert spend["judge_usd"] == pytest.approx(0.25) and spend["spent_usd"] == pytest.approx(0.25)
    judged.client.experiment_set_ceiling(exp, 0.25)
    calls = len(judged.scripted.calls)
    err = refusal(judged, run_id, force=True)
    assert (err.status, err.code) == (409, "ceiling_reached")
    assert len(judged.scripted.calls) == calls  # nothing was judged
    judged.client.experiment_set_ceiling(exp, 5.0)
    assert judged.client.run_judge(run_id, force=True)["error"] is None


def test_an_unusable_judge_model_is_an_errored_grade_with_no_secret(judged):
    run_id = slot_run(judged, 0)

    def broken(_profile):
        raise RuntimeError("boom sk-secret-123")

    main.judge_adapter_factory = broken
    body = judged.client.run_judge(run_id, force=True)
    assert "cannot be used" in body["error"] and "RuntimeError" in body["error"]
    assert "sk-secret" not in json.dumps(body)
    assert judged.client.run_scores(run_id)  # the run is unchanged and still scored
    assert scores_of(judged, run_id)["hidden_pass_rate"] is None


def test_the_cli_drive_no_longer_builds_a_judge():
    from maef_api.experiments import drive

    assert not hasattr(drive, "build_judge")
    assert "judge_factory" not in drive.run_experiment.__code__.co_varnames
