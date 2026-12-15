"""`maef experiment new` (B.3, maef#528): define an experiment from a question instead of a hand-written spec.

The question (prompt, model, skill, setting or harness) picks the one factor that differs between arms. The arms
are written as inline `overrides:` overlays in `experiments/<name>.yaml`, so no `agent.yaml` is touched, and
`fixed:` lists every other factor in `spec.FACTORS`, which is the fairness proof `inspect_spec` checks. This module
adds no spec logic: the generated text is validated by `experiments.spec.inspect_spec` before anything is written,
and the cost estimate is `experiments.cost.estimate`. Nothing here calls a model."""

import argparse
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import harnesses
from .bench import suites
from .experiments import cost, power
from .experiments import spec as spec_mod
from .models import VARIANT_NAME_PATTERN, ModelSettings
from .project import project_root

EXIT_OK, EXIT_FAILURE, EXIT_USAGE = 0, 1, 2

QUESTIONS = ("prompt", "model", "skill", "setting", "harness")
QUESTION_HELP = {
    "prompt": "does one instructions file work better than another",
    "model": "does one model profile work better than another",
    "skill": "does a skill help (the agent with it against without it)",
    "setting": "does a model setting (temperature, reasoning_effort, ...) matter",
    "harness": "does the loop that runs the agent (harness) matter",
}
# seeds x repeats per size. Noise level 0 only: the first experiment tests one thing on the plain task.
SIZES: dict[str, tuple[int, int]] = {"smoke": (5, 1), "standard": (20, 2), "thorough": (40, 3)}
SIZE_HELP = {
    "smoke": "a quick check that the experiment runs (minutes)",
    "standard": "enough to see a medium-sized difference",
    "thorough": "enough to see a small difference (slow)",
}
# Power.py needs a within-instance SD; with no pilot there is none. 0.3 is a stand-in for a 0..1 pass-rate metric.
ASSUMED_WITHIN_SD = 0.3
METRICS = ["hidden_pass_rate", "tokens_total", "cost_usd", "turns"]
SETTING_KEYS = tuple(n for n in ModelSettings.model_fields if n != "extra")


class NewError(Exception):
    """A usage problem the user fixes by changing the command; the message says how."""


@dataclass
class Answers:
    name: str | None = None
    agent: str | None = None
    question: str | None = None
    task: str | None = None
    size: str | None = None
    a: str | None = None
    b: str | None = None
    skill: str | None = None
    setting: str | None = None
    values: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower())[:limit].strip("-") or "x"


def _arm_name(text: str) -> str:
    name = _slug(text)
    if not re.fullmatch(VARIANT_NAME_PATTERN, name):
        name = f"arm-{name}"
    return name


# --- what the flags must contain ---


def missing_flags(a: Answers) -> list[str]:
    """The flags a script still has to give; each entry names the flag and what it takes."""
    missing = []
    for flag, value, hint in (
        ("--agent", a.agent, "an agent id"),
        ("--question", a.question, "one of " + "|".join(QUESTIONS)),
        ("--task", a.task, "a task family"),
        ("--size", a.size, "one of " + "|".join(SIZES)),
    ):
        if not value:
            missing.append(f"{flag} ({hint})")
    needs = {
        "prompt": [("--a", a.a, "instructions file A"), ("--b", a.b, "instructions file B")],
        "model": [("--a", a.a, "model profile A"), ("--b", a.b, "model profile B")],
        "skill": [("--skill", a.skill, "the skill to compare with and without")],
        "setting": [("--setting", a.setting, "a model setting key"), ("--values", a.values, "V1,V2[,...]")],
        "harness": [("--a", a.a, "harness A"), ("--b", a.b, "harness B")],
    }
    for flag, value, hint in needs.get(a.question or "", []):
        if not value:
            missing.append(f"{flag} ({hint})")
    return missing


# --- building the spec ---


def _agent_dir(definitions, agent_id: str) -> Path:
    return definitions.agents.root / agent_id


def _instructions_ref(definitions, agent_id: str, text: str) -> str:
    """A path the overlay can use: relative to the agent folder (pinned files must live inside it)."""
    base = _agent_dir(definitions, agent_id).resolve()
    for candidate in (Path(text), base / text):
        path = candidate.expanduser()
        if path.is_file():
            resolved = path.resolve()
            if resolved.is_relative_to(base):
                return resolved.relative_to(base).as_posix()
            raise NewError(
                f"{text}: instructions files must live in the agent's folder ({base}); copy it there and pass its name"
            )
    raise NewError(f"{text}: no such file (looked in the current folder and in {base})")


def _skill_ref(definitions, agent, skill: str) -> tuple[str, bool]:
    """(path as the agent lists it or as a file in its folder, whether the agent already has it)."""
    for listed in agent.skills:
        if skill in (listed, Path(listed).name, Path(listed).stem):
            return listed, True
    base = _agent_dir(definitions, agent.id).resolve()
    for candidate in (skill, f"skills/{skill}", f"skills/{skill}.md"):
        if (base / candidate).is_file() and (base / candidate).resolve().is_relative_to(base):
            return candidate, False
    have = ", ".join(agent.skills) or "none"
    raise NewError(f"skill {skill!r} is not one of {agent.id}'s skills ({have}) and is not a file in {base}")


def _profile_id(definitions, text: str) -> str:
    known = [p.id for p in definitions.profiles.list_profiles()]
    if text not in known:
        raise NewError(f"model profile {text!r} not found; available: {', '.join(known) or 'none (see `maef init`)'}")
    return text


def _setting_values(key: str, raw: str) -> list[tuple[str, Any]]:
    if key not in SETTING_KEYS:
        raise NewError(f"unknown setting {key!r}; known: {', '.join(SETTING_KEYS)}")
    texts = [v.strip() for v in raw.split(",") if v.strip()]
    if len(texts) < 2 or len(set(texts)) != len(texts):
        raise NewError("--values needs at least two different values, comma separated (for example 0,0.7)")
    out: list[tuple[str, Any]] = []
    for text in texts:
        try:
            value = ModelSettings.model_validate({key: yaml.safe_load(text)})
        except ValueError as exc:
            why = str(exc).splitlines()[-1] if str(exc) else ""
            raise NewError(f"--values {text!r} is not valid for {key}: {why}") from None
        out.append((text, getattr(value, key)))
    return out


@dataclass
class Design:
    arms: dict[str, tuple[str, dict[str, Any] | None, str]]  # name -> (agent ref, overlay, comment)
    differing: str  # the factor in spec_mod.FACTORS under test
    question_text: str
    note: str  # how the arms differ, as a YAML comment line


def build_design(definitions, a: Answers) -> Design:
    agent = definitions.agents.get_agent(a.agent or "")
    if agent is None:
        known = ", ".join(x.id for x in definitions.agents.list_agents())
        raise NewError(f"agent {a.agent!r} not found; available: {known or 'none'}")
    q = a.question
    if q == "prompt":
        refs = [_instructions_ref(definitions, agent.id, t) for t in (a.a or "", a.b or "")]
        if refs[0] == refs[1]:
            raise NewError("--a and --b are the same file; the arms would be identical")
        names = [_arm_name(Path(r).stem) for r in refs]
        if names[0] == names[1]:
            names = ["a", "b"]
        return Design(
            {n: (agent.id, {"instructions": r}, f"instructions: {r}") for n, r in zip(names, refs, strict=True)},
            "instructions",
            f"Does {agent.id} do better with {refs[0]} or {refs[1]} as its instructions?",
            "the arms differ in the instructions file (overrides.instructions)",
        )
    if q == "model":
        ids = [_profile_id(definitions, t) for t in (a.a or "", a.b or "")]
        if ids[0] == ids[1]:
            raise NewError("--a and --b are the same model profile; the arms would be identical")
        return Design(
            {_arm_name(i): (agent.id, {"runtime": {"model_profile": i}}, f"model profile {i}") for i in ids},
            "model_profile",
            f"Does {agent.id} do better on {ids[0]} or on {ids[1]}?",
            "the arms differ in the model profile (overrides.runtime.model_profile)",
        )
    if q == "skill":
        ref, has = _skill_ref(definitions, agent, a.skill or "")
        edit = {"skills": {"remove": [ref]} if has else {"add": [ref]}}
        with_arm = (agent.id, None if has else edit, f"with {ref}")
        without = (agent.id, edit if has else None, f"without {ref}")
        return Design(
            {"with-skill": with_arm, "without-skill": without},
            "skills",
            f"Does the {Path(ref).stem} skill help {agent.id}?",
            f"the arms differ in one skill, {ref} (overrides.skills)",
        )
    if q == "setting":
        pairs = _setting_values(a.setting or "", a.values or "")
        key = a.setting or ""
        names = [_arm_name(f"{key}-{t}") for t, _ in pairs]
        if len(set(names)) != len(names):
            raise NewError("--values give arms with the same name; use clearly different values")
        return Design(
            {
                n: (agent.id, {"runtime": {"model": {key: v}}}, f"{key} = {t}")
                for n, (t, v) in zip(names, pairs, strict=True)
            },
            "runtime_settings",
            f"Does {key} ({', '.join(t for t, _ in pairs)}) change how {agent.id} does?",
            f"the arms differ in one model setting, {key} (overrides.runtime.model.{key})",
        )
    if q == "harness":
        names = [(a.a or "").strip(), (a.b or "").strip()]
        for n in names:
            if harnesses.get(n) is None:
                raise NewError(f"harness {n!r} not found; available: {', '.join(harnesses.REGISTRY)}")
        if names[0] == names[1]:
            raise NewError("--a and --b are the same harness; the arms would be identical")
        return Design(
            {_arm_name(n): (agent.id, {"runtime": {"harness": n}}, f"harness {n}") for n in names},
            "harness",
            f"Does the {names[0]} or the {names[1]} harness do better for {agent.id}?",
            "the arms differ in the harness (overrides.runtime.harness)",
        )
    raise NewError(f"--question must be one of {', '.join(QUESTIONS)}")


def _flow(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)  # a JSON string is a valid YAML double-quoted scalar
    return yaml.safe_dump(value, default_flow_style=True, sort_keys=False, width=1000).strip()


def render_spec(name: str, design: Design, agent, task: str, size: str, budget: dict[str, int]) -> str:
    seeds, repeats = SIZES[size]
    fixed = [f for f in spec_mod.FACTORS if f != design.differing]
    lines = [
        f"# {name}: written by `maef experiment new`; check it with `maef experiment plan experiments/{name}.yaml`.",
        "schema_version: maef.dev/v1alpha1",
        f"id: {name}  # the experiment's name; lowercase letters, digits and hyphens",
        f"question: {_flow(design.question_text)}  # what you want to find out, in one sentence",
        "# arms: the things you compare. Each is an agent, plus an `overrides:` overlay that changes one thing;",
        f"# {design.note}.",
        "arms:",
    ]
    for arm, (ref, overlay, comment) in design.arms.items():
        lines.append(f"  {arm}:  # {comment}")
        lines.append(f"    agent: {ref}")
        if overlay is not None:
            lines.append(f"    overrides: {_flow(overlay)}")
    lines += [
        "# fixed: the factors that must be identical in every arm. The spec is refused if an arm changes one, so a",
        f"# difference in the results can only come from {design.differing}, the one thing under test.",
        f"fixed: [{', '.join(fixed)}]",
        "task:",
        f"  family: {task}  # the task family the agent works on; `maef task` makes your own",
        "  noise_levels: [0]  # 0 is the plain task; 1 and 2 add distractions",
        f"  seeds: {{start: 1, count: {seeds}}}  # how many different task instances ({size}: {seeds})",
        "# split: dev keeps the held-out validation and test seeds untouched until you make a final comparison.",
        "split: dev",
        f"repeats: {repeats}  # runs of the same instance per arm, to measure how much the result varies by chance",
        f"metrics: [{', '.join(METRICS)}]  # what the report compares",
        "# budget_per_run: the same cap for every arm (it comes from the agent's own budget).",
        f"budget_per_run: {_flow(budget)}",
        "# ceiling_usd: 2.0  # uncomment to stop the experiment when its spend reaches this amount",
        "",
    ]
    return "\n".join(lines)


# --- reporting ---


def check_name(name: str) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", name):
        raise NewError(
            f"{name!r} is not a valid experiment name: use lowercase letters, digits and hyphens, starting with a "
            "letter, 2 to 63 characters (for example `prompt-ab`)"
        )


def default_name(a: Answers) -> str:
    stem = {"skill": a.skill, "setting": a.setting}.get(a.question or "")
    return _slug(f"{a.agent}-{a.question}" + (f"-{Path(stem).stem}" if stem else ""), 62)


def power_lines(size: str, arms: int, seeds: int, repeats: int) -> list[str]:
    comp = power.Components(
        between=None, within=ASSUMED_WITHIN_SD, instances=seeds, seeds=seeds, repeats=repeats, noise_levels=1, arms=arms
    )
    mde = power.minimum_detectable_effect(comp, seeds, repeats)
    pw = power.paired_power(seeds, repeats, ASSUMED_WITHIN_SD, 0.2)
    lines = [
        f"size {size}: {seeds} seeds x {repeats} repeat(s), {arms} arms",
        f"expected: detects a difference of about {mde:.2f} (on a 0 to 1 metric) with 80% power; "
        f"power to detect 0.20 is {pw:.0%}",
        f"assumption: no pilot exists, so this assumes a run-to-run spread (SD) of {ASSUMED_WITHIN_SD} on the "
        "pass rate; run a pilot and `maef experiment power` for a measured value",
    ]
    if size == "smoke":
        lines.append("smoke is for checking that it runs, not for a verdict")
    return lines


def worst_case_tokens(definitions, spec, arms) -> int:
    """The tokens the ledger reserves for the whole plan: each run's worst case, capped by its budget."""
    from .ledger import worst_case_tokens as bound
    from .runs import _prompt_bytes
    from .tools import builtin_specs

    task_bytes = cost._task_bytes(spec)
    per_arm = {}
    for arm in arms:
        pinned = definitions.resolve(arm.agent_ref, revision=arm.revision, overrides=spec.arms[arm.name].overrides)
        prompt = _prompt_bytes(pinned, "", builtin_specs(pinned.agent.tools)) + task_bytes
        per_arm[arm.name] = min(arm.budget.max_tokens, bound(arm.budget, pinned.profile.max_output_tokens, prompt))
    return sum(per_arm[r.arm] for r in spec_mod.plan_runs(spec))


# --- interactive prompts ---


def _is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _ask(label: str, default: str | None = None, choices: list[tuple[str, str]] | None = None) -> str:
    """Ask on the terminal. With `choices` ((value, help) pairs) the answer is a number or the value itself."""
    if choices:
        print(f"{label}:")
        for i, (value, text) in enumerate(choices, 1):
            print(f"  {i}. {value}" + (f"  ({text})" if text else ""))
    shown = f" [{default}]" if default else ""
    while True:
        answer = input(f"{label if not choices else 'choose'}{shown}: ").strip()
        if not answer and default is not None:
            return default
        if choices and answer.isdigit() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1][0]
        if choices and answer in [c[0] for c in choices]:
            return answer
        if answer and not choices:
            return answer
        print("please answer with one of the listed numbers" if choices else "an answer is needed")


def prompt_missing(a: Answers, definitions, root: Path) -> None:
    """Fill what the flags left out, asking on the terminal. Only called when stdin is a TTY."""
    if not a.agent:
        agents = [(x.id, x.description[:70]) for x in definitions.agents.list_agents()]
        if not agents:
            raise NewError("this project has no agents (see `maef init`)")
        a.agent = _ask("agent to test", agents[0][0], agents)
    if not a.question:
        a.question = _ask("what do you want to find out", None, [(q, QUESTION_HELP[q]) for q in QUESTIONS])
    agent = definitions.agents.get_agent(a.agent)
    if agent is None:
        raise NewError(f"agent {a.agent!r} not found")
    if a.question == "prompt":
        a.a = a.a or _ask("instructions file A (in the agent's folder)", agent.instructions)
        a.b = a.b or _ask("instructions file B")
    elif a.question == "model":
        profiles = [(p.id, "") for p in definitions.profiles.list_profiles()]
        if len(profiles) < 2:
            raise NewError("a model comparison needs two model profiles; this project has fewer")
        a.a = a.a or _ask("model profile A", None, profiles)
        a.b = a.b or _ask("model profile B", None, [p for p in profiles if p[0] != a.a])
    elif a.question == "skill":
        listed = [(s, "") for s in agent.skills]
        a.skill = a.skill or (_ask("skill to test", None, listed) if listed else _ask("skill file to test"))
    elif a.question == "setting":
        a.setting = a.setting or _ask("setting", "temperature", [(k, "") for k in SETTING_KEYS])
        a.values = a.values or _ask("values to compare, comma separated (for example 0,0.7)")
    elif a.question == "harness":
        options = [(h, "") for h in harnesses.REGISTRY]
        a.a = a.a or _ask("harness A", None, options)
        a.b = a.b or _ask("harness B", None, [h for h in options if h[0] != a.a])
    if not a.task:
        families = suites.known_family_ids(root)
        a.task = _ask("task family", families[0], [(f, "") for f in families])
    if not a.size:
        a.size = _ask("size", "standard", [(s, SIZE_HELP[s]) for s in SIZES])
    if not a.name:
        a.name = _ask("experiment name", default_name(a))


# --- the command ---


def add_arguments(s: argparse.ArgumentParser) -> None:
    s.add_argument("name", nargs="?", metavar="NAME", help="experiment name (default: from the agent and question)")
    s.add_argument("--agent", metavar="ID", help="the agent to test")
    s.add_argument("--question", choices=QUESTIONS, help="what is under test: " + "; ".join(QUESTIONS))
    s.add_argument("--task", metavar="FAMILY", help="the task family (built in, or a suite under tasks/)")
    s.add_argument("--size", choices=tuple(SIZES), help="smoke 5x1, standard 20x2, thorough 40x3 (seeds x repeats)")
    s.add_argument("--a", metavar="X", help="prompt: instructions file; model: model profile; harness: harness")
    s.add_argument("--b", metavar="X", help="the second of --a")
    s.add_argument("--skill", metavar="NAME", help="skill: the skill to compare with and without")
    s.add_argument("--setting", metavar="KEY", help="setting: the model setting, for example temperature")
    s.add_argument("--values", metavar="V1,V2", help="setting: the values to compare")
    s.add_argument("--force", action="store_true", help="overwrite an existing experiments/NAME.yaml")
    s.add_argument("--yes", action="store_true", help="run it without asking")
    s.add_argument("--no-run", action="store_true", help="write the spec only; do not ask to run it")


def run(
    args,
    *,
    run_fn: Callable[[Path], int] | None = None,
    history=None,
    interactive: bool | None = None,
) -> int:
    root = project_root()
    out = sys.stdout
    a = Answers(
        name=args.name, agent=args.agent, question=args.question, task=args.task, size=args.size,
        a=args.a, b=args.b, skill=args.skill, setting=args.setting, values=args.values,
    )  # fmt: skip
    tty = _is_tty() if interactive is None else interactive
    try:
        definitions = spec_mod.project_definitions(root)
        if tty:
            prompt_missing(a, definitions, root)
        elif missing := missing_flags(a):
            raise NewError("not a terminal, so nothing can be asked; these flags are missing: " + "; ".join(missing))
        if (a.question or "") not in QUESTIONS or (a.size or "") not in SIZES:
            raise NewError(f"--question is one of {', '.join(QUESTIONS)}; --size is one of {', '.join(SIZES)}")
        if not tty and (still := missing_flags(a)):
            raise NewError("missing flags: " + "; ".join(still))
        name = a.name or default_name(a)
        check_name(name)
        path = root / "experiments" / f"{name}.yaml"
        if path.exists() and not args.force:
            raise NewError(f"{path} exists; use --force to overwrite, or choose another name")
        design = build_design(definitions, a)
        agent = definitions.agents.get_agent(a.agent or "")
        if agent is None:  # build_design found it a moment ago
            raise NewError(f"agent {a.agent!r} not found")
        budget = {"max_tokens": agent.budget.max_tokens, "max_turns": agent.budget.max_turns}
        text = render_spec(name, design, agent, a.task or "", a.size or "", budget)
        checked = spec_mod.inspect_spec(yaml.safe_load(text), definitions)
        problems = [e for e in checked.errors if e.code != spec_mod._NO_MODEL_PROFILES]
        if problems or checked.spec is None:
            for e in problems or checked.errors:
                print(f"error: {e}", file=sys.stderr)
            print("nothing was written", file=sys.stderr)
            return EXIT_USAGE
    except NewError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    return write_plan_and_run(
        root,
        definitions,
        path,
        text,
        differing=design.differing,
        size=a.size or "",
        no_run=args.no_run,
        yes=args.yes,
        run_fn=run_fn,
        history=history,
        tty=tty,
        out=out,
    )


def write_plan_and_run(
    root: Path,
    definitions,
    path: Path,
    text: str,
    *,
    differing: str,
    size: str,
    no_run: bool,
    yes: bool,
    run_fn: Callable[[Path], int] | None,
    history=None,
    tty: bool = False,
    out=None,
) -> int:
    """Write the spec, show the plan (runs, power, worst-case tokens, cost estimate, lint) and, unless `no_run`,
    ask before running it with `run_fn` (`yes` skips the question). Shared by `experiment new` and the gate."""
    from .lint import lint_experiments

    out = out or sys.stdout
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    shown = path.relative_to(root).as_posix()
    print(f"wrote {shown}", file=out)

    loaded = spec_mod.load_spec_file(path, definitions)
    spec = loaded.spec
    if spec is None:
        print(f"error: the spec just written does not load: {'; '.join(map(str, loaded.errors))}", file=sys.stderr)
        return EXIT_FAILURE
    runs = spec_mod.plan_runs(spec)
    seeds, repeats = SIZES[size]
    print(f"arms: {', '.join(spec.arms)} (under test: {differing})", file=out)
    print(
        f"runs: {len(runs)} ({len(spec.arms)} arms x {len(spec.planned_seeds())} seeds x {repeats} repeats)", file=out
    )
    for line in power_lines(size, len(spec.arms), seeds, repeats):
        print(line, file=out)
    if loaded.ok:
        print(f"worst-case tokens: {worst_case_tokens(definitions, spec, loaded.arms):,}", file=out)
        profiles = {
            x.name: definitions.resolve(x.agent_ref, revision=x.revision, overrides=spec.arms[x.name].overrides).profile
            for x in loaded.arms
        }
        print(cost.render(cost.estimate(spec, loaded.arms, profiles, history)), file=out)
    else:
        print("worst-case tokens and cost: not computed (" + "; ".join(str(e) for e in loaded.errors) + ")", file=out)
    findings = [f for f in lint_experiments(root) if f.path == shown]
    if findings:
        for f in findings:
            print(f"lint: {f}", file=out)
    else:
        print("lint: ok", file=out)

    if any(f.severity == "error" for f in findings):
        return EXIT_FAILURE
    if no_run or run_fn is None:
        return EXIT_OK
    if not yes:
        if not tty:
            print(f"not running (no terminal); start it with `maef experiment run {shown}`", file=out)
            return EXIT_OK
        try:
            answer = input("Run it now? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print(f"not running; start it with `maef experiment run {shown}`", file=out)
            return EXIT_OK
    return run_fn(path)
