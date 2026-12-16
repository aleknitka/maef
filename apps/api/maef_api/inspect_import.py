"""Importing Inspect AI tasks as MAEF task suites (S1.1, maef#595).

Inspect AI (UK AI Safety Institute, MIT) is a Python evaluation framework with thousands of ready tasks
(`inspect_evals`). An Inspect `Task` is a dataset of `Sample`s (input, target, id, metadata, choices, files,
sandbox), a solver chain and a scorer. This module maps one onto a MAEF suite - `tasks/<id>/task.yaml` plus
`cases.jsonl` - and records where it came from in a `source:` block, so an imported set can be traced and
reproduced. The design is in docs/INSPECT.md.

`inspect_ai` and `inspect_evals` are an optional extra (`inspect`): they are imported lazily, only when
`maef task import --inspect` asks for them, and a missing extra is a clear message, not a crash.

What is mapped:

* dataset samples -> cases (`input` -> the prompt field, `target` -> `expected`, `id`, scalar metadata as tags);
* the scorer -> a MAEF grader (built-in where the semantics match, `judge` for model-graded ones);
* the solver is checked: single-turn generation is fine, an agentic or tool-using solver is refused;
* `files`, per-sample sandboxes, extra epochs and non-scalar metadata are listed as not represented - never
  dropped silently.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from typing import Any

import yaml

from .bench.suites import ID_PATTERN, MAX_CASES

# Solver names we can represent, by registry short name: a plain generation loop (and the multiple-choice
# formatter, whose prompt we reproduce ourselves). Everything else is refused or listed.
_OK_SOLVERS = {"generate", "multiple_choice"}
_WARN_SOLVERS = {
    "prompt_template": "its prompt template is not applied; the case `input` is used as the question",
    "system_message": "its system message is not applied",
    "chain_of_thought": "its 'think step by step' instruction is not added",
}
_MAX_FIELD_CHARS = 100_000


class InspectImportError(Exception):
    """An Inspect task that cannot be imported; the message says what to change."""


@dataclass
class ImportedSuite:
    """A mapped suite, ready to write: `task.yaml` content, cases and what was (not) represented."""

    id: str
    task: dict[str, Any]
    cases: list[dict[str, Any]]
    mapped: list[str] = field(default_factory=list)
    not_represented: list[str] = field(default_factory=list)
    extra_files: dict[str, str] = field(default_factory=dict)

    def files(self) -> dict[str, str]:
        body = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in self.cases)
        return {
            "task.yaml": yaml.safe_dump(self.task, sort_keys=False, allow_unicode=True),
            "cases.jsonl": body,
            **self.extra_files,
        }


# --- loading (lazy: the inspect extra) ---


def _loader():
    try:
        from inspect_ai._eval.loader import load_tasks, registry_info, registry_params
    except ImportError as exc:
        raise InspectImportError(
            "importing Inspect AI tasks needs the `inspect` extra: run `uv sync --extra inspect` "
            "(or `pip install inspect-ai inspect-evals`) and try again"
        ) from exc
    return load_tasks, registry_info, registry_params


def _installed(dist: str) -> str | None:
    try:
        return version(dist)
    except PackageNotFoundError:
        return None


def load_inspect_tasks(ref: str) -> list[Any]:
    """The Inspect tasks a reference names (`inspect_evals/hellaswag` or a local `.py` file)."""
    load_tasks, _info, _params = _loader()
    ref = (ref or "").strip()
    if not ref:
        raise InspectImportError("--inspect needs a task: `inspect_evals/<task>` or a path to a local .py file")
    try:
        tasks = load_tasks([ref])
    except Exception as exc:  # Inspect raises many types; one message for the user
        raise InspectImportError(f"cannot load the Inspect task {ref!r}: {exc}") from exc
    if not tasks:
        raise InspectImportError(f"the Inspect task {ref!r} loaded no task")
    return tasks


# --- small conversions ---


def _short(name: str | None, fn: Any) -> str:
    if name:
        return name.rsplit("/", 1)[-1]
    qualname = getattr(fn, "__qualname__", getattr(fn, "__name__", "?"))
    return qualname.split(".<locals>")[0].rsplit(".", 1)[-1]


def _registry(fn: Any) -> tuple[str | None, dict[str, Any]]:
    _load, registry_info, registry_params = _loader()
    try:
        return registry_info(fn).name, dict(registry_params(fn))
    except Exception:  # noqa: BLE001  # a custom scorer is not a registry object
        return None, {}


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value


def _input_text(value: Any, notes: set[str]) -> str:
    """A sample input as prompt text: a string as is, chat messages flattened with their roles."""
    if isinstance(value, str):
        return value
    parts = []
    for message in value:
        text = getattr(message, "text", None) or getattr(message, "content", "")
        role = getattr(message, "role", "user")
        parts.append(str(text) if role == "user" else f"{role}: {text}")
    if len(parts) > 1:
        notes.add("multi-message inputs are flattened into one text, keeping each role as a prefix")
    return "\n\n".join(parts)


def _choices_text(choices: list[str]) -> str:
    if len(choices) > 26:
        raise InspectImportError(f"a sample has {len(choices)} choices; only A-Z are supported")
    return "\n".join(f"{chr(ord('A') + i)}) {c}" for i, c in enumerate(choices))


def _sandbox_text(spec: Any) -> str | None:
    if spec is None:
        return None
    if isinstance(spec, str):
        return spec
    if isinstance(spec, (tuple, list)):
        return " ".join(str(x) for x in spec)
    kind, config = getattr(spec, "type", None), getattr(spec, "config", None)
    return " ".join(str(x) for x in (kind, config) if x) or str(spec)


def _suite_id(ref: str) -> str:
    name = ref.split("@")[0].rstrip("/").rsplit("/", 1)[-1]
    if name.endswith(".py"):
        name = name[:-3]
    suite_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:63].strip("-")
    return suite_id if suite_id and re.fullmatch(ID_PATTERN, suite_id) else "inspect-task"


# --- the mapping ---


def _map_scorer(scorer: Any, profile: str | None) -> tuple[dict[str, Any], str, str | None, list[str]]:
    """(grader, what it was, answer format, notes) for one Inspect scorer."""
    name, params = _registry(scorer)
    short = _short(name, scorer)
    notes: list[str] = []
    if short == "exact":
        return {"type": "exact"}, short, "Reply with the answer only.", notes
    if short == "match":
        location = params.get("location", "end")
        ignore_case = bool(params.get("ignore_case", True))
        flags = ["ignorecase"] if ignore_case else []
        if params.get("numeric"):
            notes.append("match(numeric=True) is approximated by the number grader (last number, no tolerance)")
            return (
                {"type": "number", "extract": "last_number"},
                short,
                "Reply with the number only.",
                notes,
            )
        if location == "end":
            return (
                {"type": "regex", "pattern": r"{expected}\s*$", "flags": flags},
                short,
                "Reply with the answer only.",
                notes,
            )
        if location == "begin":
            return (
                {"type": "regex", "pattern": r"^\s*{expected}", "flags": flags},
                short,
                "Reply with the answer only.",
                notes,
            )
        if location == "exact":
            return (
                {"type": "exact", "normalize": ["case", "whitespace"]},
                short,
                "Reply with the answer only.",
                notes,
            )
        return {"type": "contains", "ignore_case": ignore_case}, short, "Reply with the answer only.", notes
    if short == "includes":
        return (
            {"type": "contains", "ignore_case": bool(params.get("ignore_case", True))},
            short,
            "Answer in a sentence.",
            notes,
        )
    if short == "choice":
        return {"type": "choice"}, short, "Reply with the letter of the correct choice only (for example A).", notes
    if short == "answer":
        pattern = str(params.get("pattern", "letter"))
        if pattern == "letter":
            return (
                {"type": "choice"},
                short,
                "Reply with the letter of the correct choice only (for example A).",
                notes,
            )
        notes.append(f"answer extraction (pattern {pattern!r}) is not represented; the whole reply is graded")
        return (
            {"type": "exact", "normalize": ["case", "whitespace"]},
            short,
            "Reply with the answer only.",
            notes,
        )
    if short == "pattern":
        pattern = str(params.get("pattern", ""))
        if not pattern:
            raise InspectImportError("the Inspect pattern scorer has no pattern")
        if "{expected}" in pattern:
            notes.append("the pattern contains {expected}, which the regex grader substitutes; check it")
        return {"type": "regex", "pattern": pattern}, short, "Reply with the answer only.", notes
    if short in ("model_graded_qa", "model_graded_fact"):
        if not profile:
            raise InspectImportError(
                "a model-graded Inspect scorer needs a judge: add a model profile to model-profiles/ first"
            )
        return (
            {"type": "judge", "profile": profile, "rubric": "rubric.md", "repeats": 1},
            short,
            "Answer in your own words; a judge grades it against the expected answer.",
            notes,
        )
    raise InspectImportError(
        f"the Inspect scorer {short!r} cannot be imported yet: MAEF grades with exact, contains, regex, number, "
        "choice, json_fields, python, command or judge. Edit the task's scorer or grade it another way"
    )


def _rubric(short: str, params: dict[str, Any]) -> str:
    lines = [
        f"You are grading an answer for an imported Inspect AI task ({short}).",
        "The case's `expected` value is the reference answer; the agent's answer is in `answer`.",
        "Pass the answer when it is correct and equivalent to the reference: same fact or same letter, "
        "allowing wording, case, punctuation and units. Fail it when it is wrong, missing or contradicts it.",
    ]
    if params.get("instructions"):
        lines += ["", "The original task's instructions:", str(params["instructions"])[:10_000]]
    if params.get("template"):
        lines += [
            "",
            "The original Inspect template (placeholders such as {question} are filled by Inspect, not by you):",
            str(params["template"])[:10_000],
        ]
    return "\n".join(lines) + "\n"


def _solver_names(solver: Any) -> list[str]:
    """The short registry names of a solver, flattening a chain (Inspect wraps a solver list in one)."""
    name, params = _registry(solver)
    short = _short(name, solver)
    if short != "chain":
        return [short]
    names: list[str] = []
    for group in params.get("solvers", []):
        for spec in group:
            if spec.get("name") == "chain":
                names += [s.get("name") for g in spec.get("params", {}).get("solvers", []) for s in g]
            else:
                names.append(str(spec.get("name")))
    return names or ["chain"]


def _check_solvers(task: Any, not_represented: list[str]) -> None:
    solvers = task.solver if isinstance(task.solver, list) else [task.solver]
    for solver in solvers:
        for short in _solver_names(solver):
            if short in _OK_SOLVERS:
                continue
            if short in _WARN_SOLVERS:
                not_represented.append(f"solver {short}: {_WARN_SOLVERS[short]}")
                continue
            raise InspectImportError(
                f"the Inspect solver {short!r} is not a plain generation loop (an agent, tools or multi-turn). "
                "MAEF's own loop runs the agent, so importing this solver would hide it; import a task whose solver "
                "is just generate()"
            )
    if task.setup is not None:
        not_represented.append("the task's setup solvers are not applied")


def import_inspect(
    ref: str,
    *,
    limit: int | None = None,
    profile: str | None = None,
    first_target: bool = False,
    sandbox_profile: str | None = None,
    suite_id: str | None = None,
) -> ImportedSuite:
    """Load the first Inspect task named by `ref` and map it to a MAEF suite (nothing is written)."""
    return map_task(
        load_inspect_tasks(ref)[0],
        ref,
        limit=limit,
        profile=profile,
        first_target=first_target,
        sandbox_profile=sandbox_profile,
        suite_id=suite_id,
    )


def map_task(
    task: Any,
    ref: str,
    *,
    limit: int | None = None,
    profile: str | None = None,
    first_target: bool = False,
    sandbox_profile: str | None = None,
    suite_id: str | None = None,
) -> ImportedSuite:
    """Map one Inspect `Task` to a MAEF suite (not written yet). Public so a test can use an in-memory task."""
    not_represented: list[str] = []
    mapped: list[str] = []

    _check_solvers(task, not_represented)
    if task.epochs not in (None, 1):
        not_represented.append(f"epochs={_epochs_text(task.epochs)}: repeats belong to the experiment, not the suite")

    if task.scorer is None:
        raise InspectImportError("the Inspect task has no scorer, so there is nothing to grade with")
    scorers = task.scorer if isinstance(task.scorer, list) else [task.scorer]
    if len(scorers) > 1:
        not_represented.append(f"{len(scorers) - 1} more scorer(s); only the first grades the suite")
    grader, scorer_name, answer_format, scorer_notes = _map_scorer(scorers[0], profile)
    not_represented += scorer_notes
    mapped.append(f"scorer: {scorer_name} -> {grader['type']}")
    extra_files: dict[str, str] = {}
    if grader["type"] == "judge":
        _name, scorer_params = _registry(scorers[0])
        extra_files["rubric.md"] = _rubric(scorer_name, scorer_params)

    if task.dataset is None:
        raise InspectImportError("the Inspect task has no dataset")
    samples = list(task.dataset)
    if limit is not None:
        if limit < 1:
            raise InspectImportError("--limit must be at least 1")
        if limit < len(samples):
            not_represented.append(f"{len(samples) - limit} sample(s) after the first {limit} (--limit)")
            samples = samples[:limit]
    if not samples:
        raise InspectImportError("the Inspect dataset has no samples")
    if len(samples) > MAX_CASES:
        raise InspectImportError(f"{len(samples)} samples is more than the {MAX_CASES} case limit; use --limit")

    any_choices = any(s.choices for s in samples)
    if any_choices:
        mapped.append("choices: formatted A) ... in the prompt (as Inspect's multiple_choice solver does)")
    sandbox = _sandbox_text(task.sandbox)
    if sandbox:
        not_represented.append(
            f"sandbox {sandbox!r}: the suite does not run in it; use a sandbox profile in your agent"
        )
    sample_sandboxes = sum(1 for s in samples if s.sandbox is not None)
    if sample_sandboxes:
        not_represented.append(f"{sample_sandboxes} sample(s) carry their own sandbox, which is not represented")
    files = sum(1 for s in samples if s.files)
    if files:
        not_represented.append(f"{files} sample(s) carry files, which the suite format cannot place in the workspace")

    seen: set[str] = set()
    cases: list[dict[str, Any]] = []
    input_notes: set[str] = set()
    for index, sample in enumerate(samples, 1):
        text = _input_text(sample.input, input_notes)
        if len(text) > _MAX_FIELD_CHARS:
            not_represented.append(
                f"case {sample.id or index}: the input is truncated to {_MAX_FIELD_CHARS} characters"
            )
        case: dict[str, Any] = {"input": text[:_MAX_FIELD_CHARS]}
        if any_choices:
            case["choices"] = _choices_text(sample.choices or [])
        target = sample.target
        if isinstance(target, (list, tuple)):
            if len(target) == 1:
                target = target[0]
            elif first_target:
                not_represented.append(f"case {sample.id or index}: kept only the first of {len(target)} targets")
                target = target[0]
            else:
                raise InspectImportError(
                    f"case {sample.id or index} accepts {len(target)} target answers; MAEF graders compare one. "
                    "Pass --first-target to keep the first (grading then misses the others)"
                )
        case["expected"] = _jsonable(target)
        if sample.metadata:
            scalars = {k: v for k, v in sample.metadata.items() if isinstance(v, (str, int, float, bool))}
            tags = [f"{k}={v}" for k, v in scalars.items()]
            if tags:
                case["tags"] = tags
            rest = {k: _jsonable(v) for k, v in sample.metadata.items() if k not in scalars}
            if rest:
                blob = json.dumps(rest, ensure_ascii=False)
                if len(blob) <= 4000:
                    case["metadata"] = rest
                else:
                    not_represented.append(f"case {sample.id or index}: metadata is larger than 4000 characters")
        case_id = str(sample.id) if sample.id is not None else f"case-{index:05d}"
        base, n = case_id, 2
        while case_id in seen:
            case_id, n = f"{base}-{n}", n + 1
        seen.add(case_id)
        cases.append({"id": case_id, **case})

    not_represented.extend(sorted(input_notes))

    prompt = "{input}" + ("\n\n{choices}" if any_choices else "")
    source: dict[str, Any] = {"kind": "inspect", "task": ref}
    if inspect_ai := _installed("inspect-ai"):
        source["inspect_ai"] = inspect_ai
    if inspect_evals := _installed("inspect-evals"):
        source["inspect_evals"] = inspect_evals
    revision = _revision(task)
    if revision:
        source["dataset_revision"] = revision
    else:
        not_represented.append("dataset revision: not recorded (the files themselves are pinned by the suite digest)")
    if sandbox:
        source["sandbox"] = sandbox
    if sandbox_profile:
        source["sandbox_profile"] = sandbox_profile

    suite = ImportedSuite(
        id=suite_id or _suite_id(ref),
        task={
            "id": suite_id or _suite_id(ref),
            "description": f"Imported from the Inspect AI task {ref}.",
            "prompt": prompt,
            "answer_format": answer_format,
            "grader": grader,
            "source": source,
        },
        cases=cases,
        mapped=[f"dataset: {len(samples)} sample(s) -> {len(cases)} case(s)", *mapped],
        not_represented=not_represented,
        extra_files=extra_files,
    )
    return suite


def _epochs_text(epochs: Any) -> str:
    return str(getattr(epochs, "epochs", epochs))


def _revision(task: Any) -> str | None:
    """A dataset revision if the task records one (Inspect tasks rarely do; Hugging Face datasets may)."""
    metadata = task.metadata if isinstance(task.metadata, dict) else {}
    for key in ("dataset_revision", "revision"):
        if isinstance(metadata.get(key), str) and metadata[key]:
            return metadata[key]
    return None
