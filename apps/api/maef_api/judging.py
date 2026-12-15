"""Judge a finished run on the server (maef#586): the model-as-judge grader's call, with the server's credentials.

The CLI used to build the judge on the host running `maef experiment run`, so that host needed a model key. Now the
client only asks (`POST /api/v1/runs/{id}/judge`). Everything the judge needs comes from what the server stored:
the suite from its own project folder, the seed and noise from the run's experiment slot, the answer from the run's
stored `output.md`. The request carries no input. Judge usage is stored in the run's `bench` grade
(`judge_tokens_total`, `judge_cost_usd`), apart from the agent's tokens, and counts toward the experiment's
`ceiling_usd`.
"""

import contextlib
import json
import tempfile
from collections.abc import Callable
from pathlib import Path

from .adapters.base import ModelAdapter
from .artifacts import ArtifactError
from .bench.judge import build_judge
from .bench.suites import OUTPUT_FILE, SuiteError, project_suite, suite_ref
from .experiments import service as experiments_service
from .ledger import Ledger
from .manifest import ARTIFACT_NAME as MANIFEST_ARTIFACT
from .models import ModelEndpointProfile
from .scoring import service as scoring_service

GRADE_NAME = "bench"
AdapterFactory = Callable[[ModelEndpointProfile], ModelAdapter]


class JudgeRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _task_pin(ledger: Ledger, artifacts, run_id: str) -> dict | None:
    """`conditions.task` of the run's stored manifest, or None when the run has none."""
    for ref in ledger.artifacts(run_id):
        if ref.name == MANIFEST_ARTIFACT:
            try:
                task = json.loads(artifacts.read(ref))["conditions"].get("task")
            except (ArtifactError, ValueError, KeyError, TypeError, AttributeError):
                return None
            return task if isinstance(task, dict) else None
    return None


def judge_run(
    ledger: Ledger,
    artifacts,
    runs,
    run_id: str,
    *,
    force: bool = False,
    adapter_factory: AdapterFactory | None = None,
) -> dict:
    """Judge one finished run and store its `bench` grade. Raises JudgeRefused (404/409). A judge configuration
    problem is not a refusal: it is stored as an errored grade and returned with `error` set."""
    record = runs.get(run_id)
    if record is None:
        raise JudgeRefused(404, "run_not_found", "Run not found")
    if record.status not in scoring_service.TERMINAL:
        raise JudgeRefused(409, "run_not_finished", "The run has not finished.")
    pin = _task_pin(ledger, artifacts, run_id)
    root = runs.definitions.repo_root
    try:
        suite = project_suite(pin["suite"], root) if pin else None
    except SuiteError:
        raise JudgeRefused(409, "suite_changed", "The run's task suite is no longer valid.") from None
    if pin is None or suite is None or not suite.judged or record.experiment is None:
        raise JudgeRefused(409, "not_judged", "The run's task suite is not graded by a judge.")
    ref = suite_ref(suite.id, root) or {}
    now_judge, pinned_judge = ref.get("judge") or {}, pin.get("judge") or {}
    if (
        suite.digest != pin.get("digest")
        or now_judge.get("profile_digest") != pinned_judge.get("profile_digest")
        or now_judge.get("rubric_digest") != pinned_judge.get("rubric_digest")
    ):
        raise JudgeRefused(409, "suite_changed", "The task suite changed since the run; it was not judged.")
    if not force and GRADE_NAME in ledger.run_grades(run_id):
        raise JudgeRefused(409, "already_graded", "The run already has a grade; pass force=true to judge again.")
    spend = experiments_service.spend(ledger, runs, record.experiment.id)
    if spend.ceiling_usd is not None and spend.spent_usd >= spend.ceiling_usd:
        raise JudgeRefused(
            409,
            "ceiling_reached",
            f"The experiment's spend reached its ceiling of ${spend.ceiling_usd:g}; nothing judged.",
        )
    output = next((r for r in ledger.artifacts(run_id) if r.name == OUTPUT_FILE), None)
    variant = suite.sample(record.experiment.seed, record.experiment.noise)
    try:
        judge = build_judge(suite, root, adapter_factory)
    except ValueError as exc:  # a configuration problem: stored as an errored grade, the run is unchanged
        result: dict = {"passed": 0, "failed": 0, "total": 0, "errors": [], "error": str(exc)[:300]}
    else:
        with tempfile.TemporaryDirectory(prefix="maef-judge-") as tmp:
            if output is not None:
                with contextlib.suppress(ArtifactError):  # no readable answer: it is judged as an empty one
                    (Path(tmp) / OUTPUT_FILE).write_bytes(artifacts.read(output))
            result = suite.grade_run(variant, Path(tmp), judge)
    ledger.record_grade(run_id, GRADE_NAME, result)
    scoring_service.score_and_store(ledger, artifacts, run_id, pricing=scoring_service.Pricing(runs))
    return {
        "grader": GRADE_NAME,
        "result": result,
        "error": result.get("error"),
        "scores": ledger.run_scores(run_id, latest_only=True),
    }
