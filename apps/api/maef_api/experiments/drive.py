"""`maef experiment run`: create (or resume) an experiment through the API and drive its scheduler from here.

The scheduler runs in this process over `HttpBackend`; the server only stores. If this process dies, the
experiment stays `running` in the store and `run_experiment(resume=<id>)` builds a new scheduler on it. Finished
runs are graded here, the way `maef bench run` grades: the hidden-case grader needs a container runtime, so it
runs on the client and posts its raw result to the server as the run's `bench` grade.

Exit codes (the CLI's): 0 finished with no abandoned slots; 1 stopped (ceiling, user, a refusal), finished with
abandoned slots, or an API/file error; 2 invalid spec; 3 the timeout elapsed (the scheduler stops, runs already
submitted continue, and the experiment can be resumed).
"""

import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from ..bench import grade
from ..bench.judge import build_judge
from ..bench.runner import download_artifacts
from ..bench.suites import require_family
from ..client import MaefClient, MaefClientError
from ..endings import CONFIGURATION_HINTS, reason_base
from ..models import ExperimentSlot, RunRecord
from ..project import project_root
from . import splits as sp
from .cost import HistoryLookup, confirm_estimate, estimate
from .http import HttpBackend
from .run import Progress, Scheduler, SchedulerError, SchedulerResult
from .spec import load_spec_file, plan_runs, project_definitions

EXIT_OK, EXIT_FAILURE, EXIT_USAGE, EXIT_TIMEOUT = 0, 1, 2, 3
GRADE_NAME = "bench"
TIMEOUT_REASON = "timeout"

Grader = Callable[[str, list[dict], Path], dict]


def progress_line(p: Progress) -> str:
    if p.event == "stopped":
        hint = CONFIGURATION_HINTS.get(reason_base(p.reason or ""))
        return f"stopped: {p.reason}: {hint}" if hint else f"stopped: {p.reason}"
    s = p.slot
    where = f"{s.arm} seed={s.seed} noise={s.noise} repeat={s.repeat}" if s else ""
    attempt = f" attempt={p.attempt}" if p.attempt and p.attempt > 1 else ""
    return (
        f"[{p.done}/{p.total}] {p.event} {where}{attempt} run={p.run_id} (in flight {p.in_flight}, queued {p.queued})"
    )


def grade_slot(
    client: MaefClient,
    experiment_id: str,
    family,
    slot: ExperimentSlot,
    run: RunRecord,
    grader: Grader,
    judge_for: Callable[[Any], Any] | None = None,
):
    """Grade one finished run: download its artifacts, run the family grader, post its raw result as the run's
    `bench` grade (the server scores `hidden_pass_rate` from it). Returns an error text, or None when the grade
    was stored and checked cases."""
    variant = family.sample(slot.seed, slot.noise)
    result: dict[str, Any]
    with tempfile.TemporaryDirectory(prefix="maef-exp-grade-") as tmp:
        download_artifacts(client, run.id, Path(tmp))
        if getattr(family, "grades_in_process", False):
            # A task suite from files with a built-in grader: graded here from output.md, no container (maef#526).
            result = family.grade_run(variant, Path(tmp))
        elif getattr(family, "judged", False):
            # A model judge (maef#529): called from here through the model adapter; no container, no user code.
            try:
                judge = judge_for(family) if judge_for else None
            except ValueError as exc:  # a configuration problem: stored as an errored grade, the run is unchanged
                judge, result = None, {"passed": 0, "failed": 0, "total": 0, "errors": [], "error": str(exc)[:300]}
            else:
                result = family.grade_run(variant, Path(tmp), judge)
        else:
            result = grader(family.grader_source(variant), family.hidden_cases(variant), Path(tmp))
    client.run_grade(run.id, GRADE_NAME, result)  # even a failed grading is kept: the metric is then None
    checked = sum(v for v in (result.get("passed"), result.get("failed")) if isinstance(v, int))
    if result.get("error") or checked == 0:
        return str(result.get("error") or "the grader checked no cases")
    return None


def _summary(result: SchedulerResult) -> str:
    o = result.outcomes
    head = f"experiment {result.experiment_id}: {result.status}" + (
        f" ({result.stop_reason})" if result.stop_reason else ""
    )
    parts = [f"{k.replace('_', ' ')} {v}" for k, v in o.items() if v]
    lines = [head, "slots: " + (", ".join(parts) or "none")]
    lines.append(f"attempts: {result.attempts_used} ({result.retries} retries)")
    lines.append(f"spent: ${result.spent_usd:.4f}")
    if result.abandoned:
        lines.append(
            "abandoned: "
            + ", ".join(f"{k.arm}/seed={k.seed}/noise={k.noise}/repeat={k.repeat}" for k in result.abandoned)
        )
    return "\n".join(lines)


def run_experiment(
    client: MaefClient,
    spec_path: str | Path | None = None,
    *,
    resume: str | None = None,
    yes: bool = False,
    concurrency: int = 1,
    timeout: float | None = None,
    do_grade: bool = True,
    max_attempts: int = 3,
    test_split_why: str | None = None,
    no_lock: bool = False,
    grader: Grader = grade.run_grader,
    judge_factory: Callable[[Any], Any] | None = None,
    history: HistoryLookup | None = None,
    poll_seconds: float = 1.0,
    sleep: Callable[[float], object] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    input_fn: Callable[[str], str] = input,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out, err = out or sys.stdout, err or sys.stderr

    def say(text: str, stream: TextIO = err) -> None:
        print(text, file=stream, flush=True)

    backend = HttpBackend(client, no_lock=no_lock)
    try:
        if resume is not None:
            experiment_id = resume
            record = backend.experiment(experiment_id)
            if record.status == "finished":
                say(f"experiment {experiment_id} is already finished; see `maef experiment report {experiment_id}`.")
                return EXIT_OK
            say(f"resuming {experiment_id} ({record.status})")
        else:
            if spec_path is None:
                say("error: give a spec file, or --resume <experiment id>")
                return EXIT_USAGE
            definitions = project_definitions(project_root())
            checked = load_spec_file(spec_path, definitions)
            if checked.errors or checked.spec is None:
                for error in checked.errors:
                    say(str(error))
                return EXIT_USAGE
            planned = plan_runs(checked.spec)
            test_seeds = {p.seed for p in planned if p.split == "test"} if checked.spec.uses_splits else set()
            if test_seeds and not (test_split_why or "").strip():
                say(
                    f"error: the plan includes {len(test_seeds)} test-split seed(s); acknowledge with "
                    '--use-test-split --reason "<text>" (the use is logged)'
                )
                return EXIT_USAGE
            if test_seeds == set() and not checked.spec.uses_splits:
                legacy = {p.seed for p in planned if p.split == "test"}
                if legacy:
                    say(sp.unguarded_test_warning(len(legacy), len({p.seed for p in planned})))
            profiles = {a.name: definitions.resolve(a.agent_ref).profile for a in checked.arms}
            try:
                confirmed = confirm_estimate(
                    estimate(checked.spec, checked.arms, profiles, history), yes=yes, input_fn=input_fn
                )
            except EOFError:  # no terminal, or stdin closed: an unanswered prompt is a decline
                say("no answer (stdin closed); pass --yes to run non-interactively")
                say("cancelled, nothing was created")
                return EXIT_FAILURE
            if not confirmed:
                say("cancelled, nothing was created")
                return EXIT_FAILURE
            lock: dict[str, Any] = {"no_lock": True} if no_lock else {}
            created = client.experiment_create(
                Path(spec_path).read_text(encoding="utf-8"),
                test_split_why=test_split_why if test_seeds else None,
                **lock,
            )
            experiment_id = created["id"]
            say(f"created experiment {experiment_id}")
        print(f"experiment: {experiment_id}", file=out, flush=True)

        spec = backend.spec(experiment_id)
        family = require_family(spec.task.family, spec._root)

        judges: dict[str, Any] = {}

        def judge_for(fam):  # one judge (one adapter) per experiment, built when the first run needs it
            if fam.id not in judges:
                judges[fam.id] = (judge_factory or (lambda f: build_judge(f, project_root())))(fam)
            return judges[fam.id]

        def on_finished(slot: ExperimentSlot, run: RunRecord) -> None:
            if not do_grade:
                return
            try:
                problem = grade_slot(client, experiment_id, family, slot, run, grader, judge_for)
            except Exception as exc:  # noqa: BLE001  # grading must not crash the experiment
                problem = f"{type(exc).__name__}: {exc}"[:300]
            if problem:
                say(f"grading failed for run {run.id} ({slot.arm}): {problem}")

        started = clock()
        holder: dict[str, Scheduler] = {}

        def watched_sleep(seconds: float) -> None:
            sleep(seconds)
            if timeout is not None and clock() - started >= timeout:
                holder["scheduler"].stop(TIMEOUT_REASON)

        scheduler = Scheduler(
            backend,
            experiment_id,
            concurrency=concurrency,
            max_attempts=max_attempts,
            poll_seconds=poll_seconds,
            sleep=watched_sleep,
            on_finished=on_finished,
            on_progress=lambda p: say(progress_line(p)),
        )
        holder["scheduler"] = scheduler
        result = scheduler.run()
    except SchedulerError as exc:
        say(f"error: {exc} ({exc.code})")
        return EXIT_FAILURE
    except NotImplementedError as exc:
        say(f"error: {exc}")
        return EXIT_FAILURE
    except MaefClientError as exc:
        say(f"error: {exc}")
        return EXIT_FAILURE

    print(_summary(result), file=out, flush=True)
    resume_hint = f"resume with: maef experiment run --resume {experiment_id}"
    if result.status == "stopped":
        say(resume_hint)
        return EXIT_TIMEOUT if result.stop_reason == TIMEOUT_REASON else EXIT_FAILURE
    return EXIT_FAILURE if result.abandoned else EXIT_OK
