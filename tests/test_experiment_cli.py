"""`maef experiment run | status | report | list` (phase 3.5): the API routes, HttpBackend, the client-side driver."""

import copy
import functools
import io
import json
import sqlite3

import pytest
import yaml
from fastapi.testclient import TestClient

from maef_api import main
from maef_api.auth import issue_api_token
from maef_api.cli import main as cli_main
from maef_api.client import MaefClient, MaefClientError
from maef_api.experiments import drive, project_definitions
from maef_api.experiments.drive import run_experiment
from maef_api.experiments.http import HttpBackend
from maef_api.experiments.run import Scheduler, SchedulerError, SubmitRefused
from maef_api.ledger import MIGRATIONS, AdmissionError, Ledger, _split
from maef_api.models import SlotKey
from maef_api.runs import Runs
from test_api import PROFILE
from test_experiment_scheduler import Env
from test_experiment_spec import BASE, make_project
from test_experiment_store import admit, create, key

SPEC = {
    **BASE,
    "id": "cli-ab",
    "task": {"family": "bowling", "noise_levels": [0], "seeds": [1, 2]},
    "repeats": 2,
    "metrics": ["hidden_pass_rate", "tokens_total", "turns", "success_rate"],
}
PRICE_YAML = "pricing: {input_usd_per_mtok: 3, output_usd_per_mtok: 15, source: test, as_of: 2026-12-13}\n"
GOOD_GRADE = {"passed": 3, "failed": 1, "total": 4, "errors": []}


class Fake:
    """The pieces a test needs around the live API: a project, a drain for the worker, a fake grader."""

    def __init__(self, live_api, root, spec_path):
        self.api, self.root, self.spec_path = live_api, root, spec_path
        self.client = MaefClient(live_api.transport)
        self.graded: list[str] = []

    def drain(self, _seconds: float = 0) -> None:
        while self.api.finish_queued():
            pass

    def grader(self, source, cases, directory):
        self.graded.append(str(directory))
        return GOOD_GRADE

    def run(self, **kw) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        kw = {"yes": True, "sleep": self.drain, "grader": self.grader, "out": out, "err": err} | kw
        code = run_experiment(self.client, kw.pop("spec", self.spec_path), **kw)
        return code, out.getvalue(), err.getvalue()

    def only_experiment(self) -> str:
        (record,) = self.client.experiment_list()
        return record["id"]


def write_spec(root, **over):
    path = root / "experiments" / "cli.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({**SPEC, **over}, sort_keys=False))
    return path


@pytest.fixture
def fake(live_api, tmp_path, monkeypatch):
    root = make_project(tmp_path)
    monkeypatch.setenv("MAEF_HOME", str(root))
    # The fake model never calls a tool, and a sandboxed tool would need a container runtime to start the run.
    agent = root / "agents" / "tdd-engineer" / "agent.yaml"
    data = yaml.safe_load(agent.read_text())
    data["tools"] = ["read_agent_file"]
    agent.write_text(yaml.safe_dump(data, sort_keys=False))
    # The server resolves arms through the project's real definitions, not live_api's one pinned stand-in.
    monkeypatch.setattr(
        main,
        "runs",
        Runs(
            project_definitions(root),
            live_api.ledger,
            execution_enabled=main.execution_enabled,
            allow_dirty=main.allow_dirty,
        ),
    )
    return Fake(live_api, root, write_spec(root))


def price(fake):
    (fake.root / "model-profiles" / "local-default.yaml").write_text(
        PROFILE.format(id="local-default", extra=PRICE_YAML)
    )


# --- end to end ---


def test_experiment_cli_runs_a_two_arm_experiment_end_to_end(fake):
    code, out, err = fake.run()
    assert code == 0, err
    exp_id = fake.only_experiment()
    assert f"experiment: {exp_id}" in out and "finished" in out
    assert "submitted" in err and "finished" in err and "[8/8]" in err  # a progress line per event
    slots = fake.client.experiment_get(exp_id)["slots"]
    assert len(slots) == 8 and {s["run_status"] for s in slots} == {"succeeded"}
    assert len({s["run_id"] for s in slots}) == 8
    detail = fake.client.experiment_get(exp_id)
    assert detail["status"] == "finished" and detail["progress"]["done"] == detail["progress"]["total"] == 8
    assert detail["eta_seconds"] == 0
    report = fake.client.experiment_report(exp_id)
    assert set(report["arms"]) == {"with-skill", "without-skill"} and report["baseline_arm"] == "with-skill"
    for arm in report["arms"].values():
        assert arm["tokens_total"]["mean"] == 110.0 and arm["tokens_total"]["n_obs"] == 4
        assert arm["hidden_pass_rate"]["n_obs"] == 4 and arm["hidden_pass_rate"]["mean"] == pytest.approx(0.75)
        assert arm["turns"]["mean"] == 1.0 and arm["success_rate"]["mean"] == 1.0
    assert len(report["comparisons"]) == 4  # one other arm x four metrics
    assert report["losses"]["by_arm"]["with-skill"] == {"infrastructure_losses": 0, "abandoned": 0, "agent_failures": 0}
    assert len(fake.graded) == 8


def test_experiment_cli_no_grade_posts_no_scores(fake):
    code, _, _ = fake.run(do_grade=False)
    assert code == 0 and fake.graded == []
    report = fake.client.experiment_report(fake.only_experiment())
    assert report["arms"]["with-skill"]["hidden_pass_rate"]["mean"] is None
    assert "no data for metric hidden_pass_rate" in report["warnings"]


def test_experiment_cli_a_grading_failure_is_reported_and_does_not_stop_the_run(fake):
    def broken(source, cases, directory):
        return {"passed": 0, "failed": 0, "total": 0, "errors": [], "error": "no podman or docker available"}

    code, _, err = fake.run(grader=broken)
    assert code == 0 and err.count("grading failed for run") == 8 and "no podman or docker available" in err

    def crashing(source, cases, directory):
        raise RuntimeError("boom")

    # a second experiment, to see an exception from the grader is contained too
    code, _, err = fake.run(grader=crashing)
    assert code == 0 and "RuntimeError: boom" in err


def test_experiment_cli_command_runs_status_report_and_list(fake, capsys, monkeypatch):
    real = drive.run_experiment
    monkeypatch.setattr(
        drive, "run_experiment", functools.partial(real, sleep=fake.drain, grader=fake.grader, poll_seconds=0)
    )
    argv = ["experiment", "run", str(fake.spec_path), "--yes", "--concurrency", "2"]
    assert cli_main(argv, client=fake.client) == 0
    exp_id = fake.only_experiment()
    capsys.readouterr()

    assert cli_main(["experiment", "status", exp_id], client=fake.client) == 0
    text = capsys.readouterr().out
    assert "status: finished" in text and "8/8 done" in text and "with-skill" in text and "no ceiling" in text
    assert cli_main(["experiment", "status", exp_id, "--json"], client=fake.client) == 0
    assert yaml.safe_load(capsys.readouterr().out)["progress"]["total"] == 8

    assert cli_main(["experiment", "report", exp_id], client=fake.client) == 0
    text = capsys.readouterr().out
    assert text.startswith("# ") and "## Comparisons against the baseline" in text and "## Losses" in text
    assert "hidden_pass_rate@2" in text and "tokens_total@1" in text and "with-skill (baseline)" in text
    assert cli_main(["experiment", "report", exp_id, "--format", "json"], client=fake.client) == 0
    assert json.loads(capsys.readouterr().out)["arms"]["with-skill"]["tokens_total"]["n_obs"] == 4
    assert {r["format"] for r in fake.client.experiment_reports(exp_id)} == {"md", "json"}

    assert cli_main(["experiment", "list"], client=fake.client) == 0
    assert capsys.readouterr().out.startswith(exp_id)
    assert cli_main(["experiment", "status", "missing"], client=fake.client) == 1
    assert "Unknown experiment" in capsys.readouterr().err


def test_experiment_cli_run_needs_exactly_one_of_spec_and_resume(fake, capsys):
    assert cli_main(["experiment", "run"], client=fake.client) == 2
    assert cli_main(["experiment", "run", str(fake.spec_path), "--resume", "x"], client=fake.client) == 2
    assert "either a spec file or --resume" in capsys.readouterr().err


def test_experiment_cli_invalid_spec_exits_2_and_creates_nothing(fake):
    write_spec(fake.root, repeats=0)
    code, _, err = fake.run()
    assert code == 2 and "repeats" in err and fake.client.experiment_list() == []


def test_experiment_cli_declining_the_estimate_exits_1_and_creates_nothing(fake):
    code, out, err = fake.run(yes=False, input_fn=lambda prompt: "n")
    assert code == 1 and "cancelled, nothing was created" in err
    assert out == "" and fake.client.experiment_list() == []


def test_experiment_cli_an_unanswered_prompt_is_a_decline(fake):
    def closed(prompt):
        raise EOFError

    code, _out, err = fake.run(yes=False, input_fn=closed)
    assert code == 1 and "no answer (stdin closed); pass --yes" in err and "nothing was created" in err
    assert fake.client.experiment_list() == []


def test_experiment_cli_ctrl_c_at_the_prompt_creates_nothing_and_exits_130(fake, monkeypatch):
    def interrupted(prompt):
        raise KeyboardInterrupt

    real = drive.run_experiment
    monkeypatch.setattr(drive, "run_experiment", functools.partial(real, input_fn=interrupted))
    assert cli_main(["experiment", "run", str(fake.spec_path)], client=fake.client) == 130
    assert fake.client.experiment_list() == []


def test_experiment_cli_stop_command(fake, capsys):
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    assert cli_main(["experiment", "stop", exp_id, "--reason", "lunch"], client=fake.client) == 0
    assert capsys.readouterr().out.strip() == f"{exp_id}: stopped (lunch)"
    assert cli_main(["experiment", "stop", exp_id], client=fake.client) == 0
    assert "stopped (stopped_by_user)" in capsys.readouterr().out
    assert cli_main(["experiment", "stop", "missing"], client=fake.client) == 1
    assert "Unknown experiment" in capsys.readouterr().err
    fake.client.experiment_set_status(exp_id, "finished")
    assert cli_main(["experiment", "stop", exp_id], client=fake.client) == 1


# --- stopping, timeouts and resume ---


def test_experiment_cli_a_ceiling_stops_the_experiment_with_exit_1(fake):
    price(fake)
    one_run = fake.client.preview("tdd-engineer", "x")["reserved_tokens"] * 15 / 1_000_000
    write_spec(fake.root, ceiling_usd=round(one_run * 1.5, 6))
    code, _out, err = fake.run(concurrency=2)
    assert code == 1 and "stopped: ceiling" in err and "resume with: maef experiment run --resume" in err
    detail = fake.client.experiment_get(fake.only_experiment())
    assert detail["status"] == "stopped" and detail["stop_reason"] == "ceiling"
    assert detail["progress"]["done"] < 8 and detail["spend"]["ceiling_usd"] == pytest.approx(one_run * 1.5, rel=1e-3)


def test_experiment_cli_a_timeout_exits_3_and_resume_finishes_the_experiment(fake):
    ticks = iter(range(0, 10_000, 10))  # every clock read is 10 seconds later
    code, _out, err = fake.run(timeout=25, sleep=lambda s: None, clock=lambda: next(ticks))
    assert code == 3 and "resume with: maef experiment run --resume" in err
    exp_id = fake.only_experiment()
    detail = fake.client.experiment_get(exp_id)
    assert detail["status"] == "stopped" and detail["stop_reason"] == "timeout"
    assert detail["progress"]["done"] < 8
    code, _out, err = fake.run(spec=None, resume=exp_id)
    assert code == 0, err
    assert f"resuming {exp_id}" in err
    detail = fake.client.experiment_get(exp_id)
    assert detail["status"] == "finished" and detail["progress"]["done"] == 8
    assert {s["run_status"] for s in detail["slots"]} == {"succeeded"}
    assert len(fake.client.list_runs()) == 8  # nothing was run twice


def test_experiment_cli_resuming_a_finished_experiment_does_nothing(fake):
    assert fake.run()[0] == 0
    exp_id = fake.only_experiment()
    code, _, err = fake.run(spec=None, resume=exp_id)
    assert code == 0 and "already finished" in err
    assert fake.run(spec=None, resume="nope")[0] == 1


def test_experiment_cli_a_remote_stop_makes_the_driver_stop(fake):
    stopped = []

    def drain_then_stop(_s):
        fake.drain()
        if not stopped:
            stopped.append(fake.client.experiment_stop(fake.only_experiment(), "ops_said_so"))

    code, _, err = fake.run(sleep=drain_then_stop)
    assert code == 1 and "stopped: ops_said_so" in err
    detail = fake.client.experiment_get(fake.only_experiment())
    assert detail["status"] == "stopped" and detail["stop_reason"] == "ops_said_so" and detail["progress"]["done"] < 8


def test_experiment_cli_the_scheduler_sees_a_remote_stop_on_the_local_backend(tmp_path):
    env = Env(tmp_path)
    exp_id = env.experiment()

    def drain_then_stop(_s):
        env.drain()
        env.ledger.set_experiment_status(exp_id, "stopped", "someone_else")

    result = Scheduler(env.backend, exp_id, sleep=drain_then_stop).run()
    assert result.status == "stopped" and result.stop_reason == "someone_else"
    assert result.outcomes["succeeded"] == 1 and result.outcomes["planned"] == 7
    record = env.ledger.get_experiment(exp_id)
    assert record.status == "stopped" and record.stop_reason == "someone_else"
    assert Scheduler(env.backend, exp_id, sleep=lambda s: env.drain()).run().status == "finished"  # resumes


# --- HttpBackend ---


def test_experiment_cli_http_backend_maps_admission_refusals(fake):
    created = fake.client.experiment_create(fake.spec_path.read_text())
    backend = HttpBackend(fake.client)
    slot = SlotKey(experiment_id=created["id"], arm="with-skill", seed=1, noise=0, repeat=1)
    run_id = backend.submit("tdd-engineer", "task", None, slot)
    assert backend.run(run_id).status == "admitted" and backend.run("missing") is None
    with pytest.raises(SubmitRefused) as taken:
        backend.submit("tdd-engineer", "task", None, slot)
    assert taken.value.code == "slot_taken"
    backend.set_status(created["id"], "stopped", "t")
    with pytest.raises(SubmitRefused) as closed:
        backend.submit("tdd-engineer", "task", None, slot.model_copy(update={"seed": 2}))
    assert closed.value.code == "experiment_closed"
    with pytest.raises(SchedulerError):
        backend.experiment("missing")
    assert set(backend.arm_profiles(created["id"])) == {"with-skill", "without-skill"}
    assert backend.reservation("tdd-engineer", "task", None) > 0
    assert backend.spend(created["id"]).spent_usd == 0
    backend.set_ceiling(created["id"], 2.5)
    assert backend.experiment(created["id"]).ceiling_usd == 2.5
    backend.set_ceiling(created["id"], None)
    assert backend.experiment(created["id"]).ceiling_usd is None


# --- routes: scopes, errors, scores, reports ---


def http(live_api, token: str | None = None) -> TestClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(main.app, headers=headers)


def token_for(live_api, *scopes: str) -> str:
    return issue_api_token(live_api.ledger, "-".join(scopes), scopes)[1]


def test_experiment_cli_routes_require_the_right_scope(fake):
    spec_yaml = fake.spec_path.read_text()
    anonymous = http(fake.api, "maef_not-a-token")
    assert anonymous.post("/api/v1/experiments", json={"spec_yaml": spec_yaml}).status_code == 401
    assert anonymous.get("/api/v1/experiments").status_code == 401
    reader = http(fake.api, token_for(fake.api, "read"))
    runner = http(fake.api, token_for(fake.api, "runs:write"))
    writer = http(fake.api, token_for(fake.api, "experiments:write"))
    for client in (reader, runner):
        assert client.post("/api/v1/experiments", json={"spec_yaml": spec_yaml}).status_code == 403
    created = writer.post("/api/v1/experiments", json={"spec_yaml": spec_yaml})
    assert created.status_code == 201
    exp_id = created.json()["id"]
    assert writer.get("/api/v1/experiments").status_code == 403  # writing does not imply reading
    for path in ("", "/spec", "/arms", "/spend", "/report"):
        assert reader.get(f"/api/v1/experiments/{exp_id}{path}").status_code == 200, path
    assert reader.get("/api/v1/experiments").json()[0]["id"] == exp_id
    for path, body in (
        ("/stop", {}),
        ("/status", {"status": "running"}),
        ("/ceiling", {"ceiling_usd": 1}),
        ("/scores", {"run_id": "r", "scores": {"m": 1}, "source": "s"}),
        ("/slots/abandon", {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}),
        ("/slots/attempt", {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}),
    ):
        assert reader.post(f"/api/v1/experiments/{exp_id}{path}", json=body).status_code == 403, path
        assert runner.post(f"/api/v1/experiments/{exp_id}{path}", json=body).status_code == 403, path
    assert http(fake.api).post(f"/api/v1/experiments/{exp_id}/stop", json={}).status_code == 200  # admin implies all


def test_experiment_cli_unknown_experiments_are_404(fake):
    api = http(fake.api)
    for path in ("", "/spec", "/arms", "/spend", "/report"):
        response = api.get(f"/api/v1/experiments/nope{path}")
        assert response.status_code == 404, path
        assert response.json()["detail"]["code"] == "experiment_unknown"
    for path, body in (
        ("/stop", {}),
        ("/status", {"status": "running"}),
        ("/ceiling", {"ceiling_usd": 1}),
        ("/scores", {"run_id": "r", "scores": {"m": 1}, "source": "s"}),
    ):
        assert api.post(f"/api/v1/experiments/nope{path}", json=body).status_code == 404, path


def test_experiment_cli_an_invalid_spec_is_422_with_every_error(fake):
    bad = copy.deepcopy(SPEC) | {"repeats": 0}
    response = http(fake.api).post("/api/v1/experiments", json={"spec_yaml": yaml.safe_dump(bad)})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_spec"
    assert "repeats" in {e["path"] for e in detail["errors"]}
    assert all(set(e) == {"path", "message"} for e in detail["errors"])
    wrong = copy.deepcopy(SPEC) | {"task": {"family": "nope", "noise_levels": [0], "seeds": [1]}}
    response = http(fake.api).post("/api/v1/experiments", json={"spec_yaml": yaml.safe_dump(wrong)})
    assert "task.family" in {e["path"] for e in response.json()["detail"]["errors"]}
    garbage = http(fake.api).post("/api/v1/experiments", json={"spec_yaml": "a: [unclosed"})
    assert garbage.status_code == 422 and garbage.json()["detail"]["code"] == "invalid_spec"
    assert http(fake.api).get("/api/v1/experiments").json() == []
    with pytest.raises(MaefClientError) as err:
        fake.client.experiment_create(yaml.safe_dump(bad))
    assert err.value.status == 422


def test_experiment_cli_arms_with_overrides_are_created(fake):
    data = copy.deepcopy(SPEC) | {"budget_per_run": {"max_tokens": 50000}, "fixed": []}
    data["arms"] = {
        "plain": {"agent": "tdd-engineer"},
        "tuned": {"agent": "tdd-engineer", "overrides": {"budget": {"max_tokens": 100000}}},
    }
    response = http(fake.api).post("/api/v1/experiments", json={"spec_yaml": yaml.safe_dump(data)})
    assert response.status_code in (200, 201), response.text
    arms = response.json()["arms"]
    assert arms["tuned"]["definition_digest"] != arms["plain"]["definition_digest"]


def test_experiment_cli_create_stores_the_arms_and_the_spec(fake):
    text = fake.spec_path.read_text()
    created = fake.client.experiment_create(text, git_rev="abc123", shuffle_seed=5)
    assert created["status"] == "planned" and created["shuffle_seed"] == 5 and created["git_rev"] == "abc123"
    assert created["counts"]["planned"] == 8
    assert set(created["arms"]["with-skill"]) == {"agent", "fingerprint", "definition_digest", "profile_digest"}
    assert fake.client.experiment_spec(created["id"]) == text
    response = http(fake.api).get(f"/api/v1/experiments/{created['id']}/spec")
    assert response.headers["content-type"].startswith("text/yaml")
    detail = fake.client.experiment_get(created["id"])
    assert detail["progress"] == {
        "by_arm": {a: {"done": 0, "in_flight": 0, "queued": 4, "lost": 0, "abandoned": 0} for a in SPEC["arms"]},
        "total": 8,
        "done": 0,
    }
    assert detail["eta_seconds"] is None and detail["spend"]["spent_usd"] == 0
    profiles = fake.client.experiment_arms(created["id"])
    assert profiles["with-skill"]["id"] == "local-default"


def test_experiment_cli_status_and_slot_routes_report_conflicts(fake):
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    with pytest.raises(MaefClientError) as err:
        fake.client.experiment_add_attempt(slot)  # nothing was lost
    assert (err.value.status, err.value.code) == (409, "attempt_not_allowed")
    api = http(fake.api)
    other = api.post(f"/api/v1/experiments/{exp_id}/slots/abandon", json={**slot, "experiment_id": "other"})
    assert other.status_code == 422
    unknown = fake.client.experiment_abandon  # a slot the plan does not have
    with pytest.raises(MaefClientError) as err:
        unknown({**slot, "seed": 99})
    assert (err.value.status, err.value.code) == (409, "slot_unknown")
    assert fake.client.experiment_abandon(slot) == {"abandoned": True}
    assert fake.client.experiment_stop(exp_id)["stop_reason"] == "stopped_by_user"
    assert fake.client.experiment_set_status(exp_id, "finished")["status"] == "finished"
    for call in (
        lambda: fake.client.experiment_set_status(exp_id, "running"),
        lambda: fake.client.experiment_stop(exp_id),
        lambda: fake.client.experiment_abandon(slot),
    ):
        with pytest.raises(MaefClientError) as err:
            call()
        assert (err.value.status, err.value.code) == (409, "experiment_finished")
    assert api.post(f"/api/v1/experiments/{exp_id}/status", json={"status": "bogus"}).status_code == 422
    assert api.post(f"/api/v1/experiments/{exp_id}/ceiling", json={"ceiling_usd": 0}).status_code == 422


def test_experiment_cli_scores_upsert_and_must_belong_to_the_experiment(fake):
    # `style` is not in the metric registry, so the report reads it from the posted external scores.
    write_spec(fake.root, metrics=["style", "tokens_total"])
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    run_id = fake.client.submit("tdd-engineer", "task", experiment=slot)["run_id"]
    fake.drain()
    stray = fake.client.submit("tdd-engineer", "unrelated")["run_id"]
    fake.drain()
    assert fake.client.experiment_scores(exp_id, run_id, {"style": 0.25}, "t")["recorded"] == ["style"]
    fake.client.experiment_scores(exp_id, run_id, {"style": 0.75, "tone": 3}, "t2")
    scores = fake.api.ledger.experiment_scores(exp_id)
    assert [(s["metric"], s["value"], s["source"]) for s in scores] == [
        ("style", 0.75, "t2"),
        ("tone", 3.0, "t2"),
    ]
    for run in (stray, "no-such-run"):
        with pytest.raises(MaefClientError) as err:
            fake.client.experiment_scores(exp_id, run, {"style": 1}, "t")
        assert (err.value.status, err.value.code) == (409, "run_not_in_experiment")
    api = http(fake.api)
    body = {"run_id": run_id, "scores": {"Bad Name": 1}, "source": "t"}
    assert api.post(f"/api/v1/experiments/{exp_id}/scores", json=body).status_code == 422
    report = fake.client.experiment_report(exp_id)
    # one run in one arm: nothing is paired, so the comparison has no pairs and the arms show no mean
    (style,) = [c for c in report["comparisons"] if c["metric"] == "style"]
    assert style["n_pairs"] == 0 and style["dropped"]["baseline_only"] == 1
    assert report["metric_versions"]["style"] is None


def test_experiment_cli_a_report_with_no_data_has_empty_metrics(fake):
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    report = fake.client.experiment_report(exp_id)
    assert report["metrics"] == SPEC["metrics"]
    assert all(m["mean"] is None for arm in report["arms"].values() for m in arm.values())
    assert report["losses"]["total"] == {"infrastructure_losses": 0, "abandoned": 0, "agent_failures": 0}
    assert "report on an unfinished experiment" in report["warnings"]


def test_experiment_cli_the_report_counts_losses_and_prices_cost(fake):
    price(fake)
    write_spec(fake.root, metrics=["tokens_total", "cost_usd", "duration_seconds", "success_rate"])
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    store = fake.api.ledger
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    lost = fake.client.submit("tdd-engineer", "task", experiment=slot)["run_id"]
    fake.api.adapter.error = ConnectionError("down")
    fake.drain()  # the provider fails: an infrastructure ending
    assert store.get(lost).terminal_reason.startswith("provider_error")
    fake.client.experiment_add_attempt(slot)
    fake.api.adapter.error = None
    fake.client.submit("tdd-engineer", "task", experiment=slot)
    fake.drain()
    other = {**slot, "arm": "without-skill"}
    fake.client.submit("tdd-engineer@no-python-skill", "task", experiment=other)
    fake.drain()
    fake.client.experiment_abandon({**slot, "seed": 2})
    report = fake.client.experiment_report(exp_id)
    assert report["losses"]["by_arm"]["with-skill"] == {
        "infrastructure_losses": 1,
        "abandoned": 1,
        "agent_failures": 0,
    }
    arm = report["arms"]["with-skill"]
    assert arm["tokens_total"]["n_obs"] == 1 and arm["tokens_total"]["mean"] == 110
    assert arm["cost_usd"]["mean"] == pytest.approx((100 * 3 + 10 * 15) / 1_000_000)
    assert arm["success_rate"]["n_obs"] == 1 and arm["duration_seconds"]["n_obs"] == 1
    assert fake.client.experiment_spend(exp_id)["spent_usd"] == pytest.approx(2 * (100 * 3 + 10 * 15) / 1_000_000)


def test_experiment_cli_a_failed_agent_run_counts_in_the_losses_and_the_success_rate(fake):
    write_spec(fake.root, metrics=["success_rate", "tokens_total"])
    exp_id = fake.client.experiment_create(fake.spec_path.read_text())["id"]
    slot = {"experiment_id": exp_id, "arm": "with-skill", "seed": 1, "noise": 0, "repeat": 1}
    fake.client.submit("tdd-engineer", "task", budget={"max_turns": 1}, experiment=slot)
    fake.api.adapter.text = "x"
    run = fake.api.ledger.list()[0]
    fake.api.ledger.settle(run.id, tokens_used=1, status="failed", terminal_reason="turns_exhausted")
    fake.client.submit("tdd-engineer@no-python-skill", "task", experiment={**slot, "arm": "without-skill"})
    fake.drain()
    report = fake.client.experiment_report(exp_id)
    assert report["arms"]["with-skill"]["success_rate"]["mean"] == 0.0
    assert report["losses"]["by_arm"]["with-skill"]["agent_failures"] == 1


# --- the preview and the store ---


def test_experiment_cli_preview_reserves_what_admission_reserves(live_api):
    client = MaefClient(live_api.transport)
    preview = client.preview("research-analyst", "Hello there", {"max_tokens": 4000})
    run_id = client.submit("research-analyst", "Hello there", {"max_tokens": 4000})["run_id"]
    assert preview["reserved_tokens"] == live_api.ledger.get(run_id).reserved_tokens > 0
    default = client.preview("research-analyst", "Hello there")["reserved_tokens"]
    assert default == main.runs.reservation("research-analyst", "Hello there", None)


@pytest.fixture
def pstore(ledger_target):
    s = Ledger(ledger_target("scores.db"))
    s.ensure_account("default", 10_000_000)
    return s


def test_experiment_cli_scores_table_on_both_backends(pstore):
    exp = create(pstore)
    run_id = admit(pstore, key(exp, "a"))
    other = admit(pstore)
    pstore.record_scores(exp, run_id, {"m1": 0.5, "m2": 2}, "first")
    pstore.record_scores(exp, run_id, {"m1": 0.9}, "second")
    assert [(s["metric"], s["value"], s["source"]) for s in pstore.experiment_scores(exp)] == [
        ("m1", 0.9, "second"),
        ("m2", 2.0, "first"),
    ]
    with pytest.raises(AdmissionError) as err:
        pstore.record_scores(exp, other, {"m1": 1}, "x")
    assert err.value.code == "run_not_in_experiment"
    with pytest.raises(AdmissionError):
        pstore.record_scores(exp, "missing", {"m1": 1}, "x")
    facts = pstore.experiment_run_facts(exp)
    assert [(f["arm"], f["run_id"], f["turns"]) for f in facts] == [("a", run_id, 0)]


def test_experiment_cli_scores_table_exists_after_migrating_an_old_sqlite_database(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(MIGRATIONS[:11], start=1):
        for statement in _split(script):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version={n}")
    conn.close()
    Ledger(path)
    with sqlite3.connect(path) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 17
        assert {r[1] for r in check.execute("PRAGMA table_info(experiment_scores)")} == {
            "experiment_id",
            "run_id",
            "metric",
            "value",
            "source",
            "recorded_at",
        }


# --- held-out splits: the test-split guard (maef#450) ---


def _splits_spec(fake, **over):
    task = {"family": "bowling", "noise_levels": [0], "seeds": {"start": 0, "count": 2}}
    return write_spec(fake.root, task=task, **over)


def test_split_test_split_is_refused_without_the_ack_over_the_api(fake):
    path = _splits_spec(fake, split="test")
    client = http(fake.api, token_for(fake.api, "experiments:write", "read"))
    body = {"spec_yaml": path.read_text()}
    refused = client.post("/api/v1/experiments", json=body)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "test_split_requires_ack"
    blank = client.post("/api/v1/experiments", json={**body, "use_test_split": True, "test_split_why": "  "})
    assert blank.status_code == 409
    assert client.get("/api/v1/experiments").json() == []
    ok = client.post("/api/v1/experiments", json={**body, "use_test_split": True, "test_split_why": "final"})
    assert ok.status_code == 201
    audit = [r for r in fake.api.ledger.audit_after(limit=500) if r["action"] == "experiment.test_split_use"]
    assert len(audit) == 1 and audit[0]["target"] == ok.json()["id"] and "seeds=2" in audit[0]["outcome"]
    assert "tdd-engineer" in audit[0]["outcome"] and "bowling" in audit[0]["outcome"]


def test_split_cli_run_needs_the_ack_and_then_runs_audits_and_counts_the_uses(fake):
    path = _splits_spec(fake, split="test")
    code, _, err = fake.run(spec=path)
    assert code == 2 and "--use-test-split" in err and fake.client.experiment_list() == []
    code, _, err = fake.run(spec=path, test_split_why="final claim")
    assert code == 0, err
    exp_id = fake.only_experiment()
    detail = fake.client.experiment_get(exp_id)
    assert detail["test_split_uses"] == 1 and {s["split"] for s in detail["slots"]} == {"test"}
    audit = [r for r in fake.api.ledger.audit_after(limit=500) if r["action"] == "experiment.test_split_use"]
    assert len(audit) == 1 and "final claim" in audit[0]["outcome"]
    from maef_api.cli import _experiment_status_text

    assert "test split used 1 times (0 unacknowledged)" in _experiment_status_text(detail)
    # the flags go together
    assert cli_main(["experiment", "run", str(path), "--use-test-split"]) == 2


def test_split_dev_only_and_legacy_specs_need_no_ack(fake):
    dev = _splits_spec(fake, split="dev")
    code, _, err = fake.run(spec=dev)
    assert code == 0, err
    assert fake.client.experiment_get(fake.only_experiment())["test_split_uses"] == 0
    assert fake.api.ledger.test_split_uses("tdd-engineer", "bowling") == (0, 0)


def test_split_plan_prints_the_split_counts(fake, capsys):
    path = _splits_spec(fake, split=["dev", "test"])
    assert cli_main(["experiment", "plan", str(path)]) == 0
    out = capsys.readouterr().out
    assert "splits (runs):" in out and "dev" in out and "test" in out
    assert cli_main(["experiment", "validate", str(path)]) == 0
    assert "splits:" in capsys.readouterr().out


def test_split_legacy_spec_with_test_seeds_runs_without_ack_but_is_counted_and_warned(fake, capsys):
    from maef_api.cli import _experiment_status_text
    from maef_api.experiments import splits as sp

    seeds = [s for s in range(60) if sp.split_of("bowling", s) == "test"][:2] + [
        s for s in range(60) if sp.split_of("bowling", s) == "dev"
    ][:2]
    path = write_spec(fake.root, task={"family": "bowling", "noise_levels": [0], "seeds": seeds})
    code, _, err = fake.run(spec=path)
    assert code == 0, err
    assert "2 of 4 seeds are in the held-out test split; this use is recorded. Set `split:` to avoid it" in err
    detail = fake.client.experiment_get(fake.only_experiment())
    assert (detail["test_split_uses"], detail["test_split_unacknowledged"]) == (1, 1)
    assert "test split used 1 times (1 unacknowledged)" in _experiment_status_text(detail)
    (row,) = [r for r in fake.api.ledger.audit_after(limit=500) if r["action"] == "experiment.test_split_use"]
    assert row["outcome"].startswith("unacknowledged ")
    assert cli_main(["experiment", "plan", str(path)]) == 0
    assert "this use is recorded" in capsys.readouterr().out
