"""`maef agent gate` (6.3, maef#471): the command around `gate.py`. Plans and (after asking) runs the 2-arm gate
experiment on the validation split, then prints the per-metric table. Exit 0 pass, 1 fail, 2 no verdict (not enough
data, or the experiment could not be run or read)."""

import argparse
import io
import json
import re
import sys
from pathlib import Path

import yaml

from . import experiment_new as en
from . import gate
from .experiments import spec as spec_mod
from .gitrepo import GitError
from .project import project_root

EXIT_OK, EXIT_FAIL, EXIT_NO_VERDICT = gate.EXIT_PASS, gate.EXIT_FAIL, gate.EXIT_NO_VERDICT


def add_arguments(s: argparse.ArgumentParser) -> None:
    s.add_argument("agent", metavar="NAME", help="the agent to gate")
    s.add_argument("--candidate", metavar="REV", help="the revision under test: a commit sha, branch or tag")
    s.add_argument(
        "--released", metavar="REV|vN", help="the released revision (default: the agent's newest release tag, v<N>)"
    )
    s.add_argument("--size", choices=tuple(en.SIZES), default="standard", help="seeds x repeats (default standard)")
    s.add_argument("--task", metavar="FAMILY", help="the task family (default: the one the release was tested on)")
    s.add_argument(
        "--margin",
        action="append",
        default=[],
        metavar="METRIC=VALUE",
        help="override a margin; a value ending in %% is relative to the released mean (repeatable)",
    )
    s.add_argument("--metric", action="append", default=[], metavar="NAME", help="also gate this metric (repeatable)")
    s.add_argument("--yes", action="store_true", help="run it without asking")
    s.add_argument("--no-run", action="store_true", help="write and plan the experiment spec only")
    s.add_argument("--experiment", metavar="ID", help="evaluate this finished gate experiment; runs nothing")
    s.add_argument("--json", action="store_true", help="machine output on stdout (progress goes to stderr)")


def _family_from_release(root: Path, client, agent: str) -> str | None:
    """The task family the newest release was tested on: the spec of the experiment its notes name as evidence."""
    from .release import _notes

    notes = _notes(root, agent)
    if not notes:
        return None
    text = notes[max(notes)].read_text(encoding="utf-8")
    match = re.search(r"^- evidence: experiment (\S+),", text, re.M)
    if match is None:
        return None
    try:
        data = yaml.safe_load(client.experiment_spec(match.group(1)))
        return str(data["task"]["family"])
    except Exception:  # noqa: BLE001  # the spec is gone or unreadable: the caller asks for --task
        return None


def plan_and_run(
    client,
    root: Path,
    agent: str,
    released_rev: str,
    target: gate.GateTarget,
    margins: dict[str, gate.Margin],
    *,
    size: str,
    family: str | None,
    yes: bool,
    no_run: bool,
    history=None,
    out=None,
) -> str | None:
    """Write the gate spec, show the plan and estimate, ask (unless `yes`), run it. -> the experiment id when it ran
    to the end, None when it was not run (`no_run`, a declined question, no terminal)."""
    from .experiments.drive import run_experiment

    out = out or sys.stdout
    definitions = spec_mod.project_definitions(root)
    family = family or _family_from_release(root, client, agent)
    if not family:
        raise gate.GateError("give --task FAMILY: the release notes name no experiment to take the task family from")
    try:
        pins = [
            definitions.resolve(ref, revision=rev, overrides=ov)
            for ref, rev, ov in (
                (agent, released_rev, None),
                (target.agent_ref, target.revision, _overlay(target.overrides)),
            )
        ]
    except Exception as exc:  # noqa: BLE001  # ResolveError, VariantRefused, ...: one message for the user
        raise gate.GateError(f"cannot resolve the agent at those revisions: {exc}") from None
    # The budget must be the same for both arms: the smaller of the two.
    budget = {
        "max_tokens": min(p.agent.budget.max_tokens for p in pins),
        "max_turns": min(p.agent.budget.max_turns for p in pins),
    }
    spec_id = gate.gate_id(agent, released_rev, target.revision)
    text = gate.render_spec(
        spec_id, agent, released_rev, target, family=family, size=size, metrics=list(margins), budget=budget
    )
    checked = spec_mod.inspect_spec(yaml.safe_load(text), definitions)
    problems = [e for e in checked.errors if e.code != spec_mod._NO_MODEL_PROFILES]
    if problems or checked.spec is None:
        raise gate.GateError("the gate experiment is invalid: " + "; ".join(str(e) for e in problems or checked.errors))
    ran: dict[str, str] = {}

    def start(path: Path) -> int:
        captured = io.StringIO()
        code = run_experiment(client, path, yes=True, history=history, out=captured, err=sys.stderr)
        match = re.search(r"^experiment: (\S+)", captured.getvalue(), re.M)
        if match:
            ran["id"] = match.group(1)
        if code != 0:
            raise gate.GateError(
                f"the gate experiment did not finish (exit {code})"
                + (f"; resume with `maef experiment run --resume {ran['id']}`, then `maef agent gate {agent} "
                   f"--experiment {ran['id']}`" if "id" in ran else "")
            )  # fmt: skip
        return 0

    code = en.write_plan_and_run(
        root,
        definitions,
        root / "experiments" / f"{spec_id}.yaml",
        text,
        differing="revision",
        size=size,
        no_run=no_run,
        yes=yes,
        run_fn=start,
        history=history,
        tty=en._is_tty(),
        out=out,
    )
    if code != 0:
        raise gate.GateError(f"the gate experiment could not be planned (exit {code})")
    return ran.get("id")


def _overlay(overrides: dict | None):
    from .models import Variant

    return Variant.model_validate(overrides) if overrides is not None else None


def evaluate_remote(client, experiment_id: str, margins: dict[str, gate.Margin]) -> gate.GateResult:
    """Evaluate a gate experiment through the API: its spec, status and results table."""
    from .client import MaefClientError

    try:
        detail = client.experiment_get(experiment_id)
        spec = spec_mod.ExperimentSpec.model_validate(yaml.safe_load(client.experiment_spec(experiment_id)))
        table = client.experiment_results(experiment_id)
    except MaefClientError as exc:
        raise gate.GateError(f"cannot read experiment {experiment_id}: {exc}") from None
    return gate.evaluate(spec, table, margins, experiment_id=experiment_id, status=detail["status"])


def _emit(args, result: gate.GateResult) -> None:
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        for line in result.lines():
            print(line)


def run(args, client, *, history=None) -> int:
    root = project_root()
    out = sys.stderr if args.json else sys.stdout
    try:
        margins = gate.build_margins(args.margin, args.metric)
        if args.experiment:
            result = evaluate_remote(client, args.experiment, margins)
            if result.agent.split("@")[0] != args.agent:
                raise gate.GateError(f"{args.experiment} gates {result.agent}, not {args.agent}")
        else:
            if not args.candidate:
                raise gate.GateError("give --candidate REV (the revision to test), or --experiment ID to evaluate one")
            released_rev, named = gate.released_revision(root, args.agent, args.released)
            candidate_rev = gate.candidate_revision(root, args.candidate)
            print(
                f"released: {named} = {released_rev[:12]}; candidate: {args.candidate} = {candidate_rev[:12]}", file=out
            )
            experiment_id = plan_and_run(
                client, root, args.agent, released_rev, gate.GateTarget(args.agent, candidate_rev), margins,
                size=args.size, family=args.task, yes=args.yes, no_run=args.no_run, history=history, out=out,
            )  # fmt: skip
            if experiment_id is None:
                print("not run: no verdict. Start it with --yes, then evaluate with --experiment ID.", file=sys.stderr)
                return EXIT_NO_VERDICT
            result = evaluate_remote(client, experiment_id, margins)
    except (gate.GateError, GitError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_NO_VERDICT
    _emit(args, result)
    return result.exit_code
