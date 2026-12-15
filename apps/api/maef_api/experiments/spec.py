"""The experiment spec: one YAML file that defines arms, task, seeds, repeats and metrics, and its plan.

This module only validates a spec against the project's definitions and expands it into the list of runs
to execute. It runs nothing and stores nothing.

Validation collects every problem (a `SpecError` per problem, with a dotted YAML path) instead of stopping
at the first, so one pass shows the whole fix list. Arms are pinned with `Definitions.resolve`, so a spec
that cannot be pinned (unknown agent or variant, a variant that widens, a missing model profile) cannot run.

A comparison needs arms that differ, and the factors the author said are fixed must really be identical.
`FACTORS` is the one vocabulary of what an arm is made of; `fixed:` names from it, and the plan prints the
factors that differ, which is what the experiment tests.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    PrivateAttr,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails

from ..bench import suites
from ..definitions import Definitions, PinnedDefinition, ResolveError
from ..models import VARIANT_NAME_PATTERN, AgentDefinition, Budget, BudgetOverride, Variant
from ..runs import effective_budget
from ..variants import VariantError, split_ref
from . import factorial
from . import splits as split_rules

# What an arm is made of. `fixed:` names come from here; `arm_factors` computes the value of each.
FACTORS: dict[str, str] = {
    "agent": "base agent id",
    "instructions": "digest of the instructions file bytes",
    "skills": "skill file names and their digests",
    "tools": "built-in tool names",
    "mcp_servers": "MCP server references",
    "plugins": "plugin references and digests (what their contributions add is not in skills/mcp_servers)",
    "permissions": "agent permissions",
    "model_profile": "model profile id and digest",
    "sandbox_profile": "sandbox profile id and digest",
    "harness": "runtime.harness and runtime.harness_options (the loop that runs the agent)",
    "runtime_settings": "the other runtime fields: model settings (temperature, ...), skills_mode, tool_limits",
    "budget": "effective budget after budget_per_run",
}

_ARM_NAME = VARIANT_NAME_PATTERN
_NO_MODEL_PROFILES = "missing_model_profiles"


class SeedRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(ge=0)
    count: int = Field(ge=1)


class AllSeeds(BaseModel):
    """`seeds: all` (or `seeds: {all: true}`): one seed per case of a task suite from files (maef#526)."""

    model_config = ConfigDict(extra="forbid")
    all: Literal[True]

    @model_validator(mode="before")
    @classmethod
    def _word(cls, value: Any) -> Any:
        return {"all": True} if value == "all" else value


def _seed_kind(value: Any) -> str:
    if value == "all" or isinstance(value, AllSeeds) or (isinstance(value, dict) and "all" in value):
        return "seed_all"
    return "seed_range" if isinstance(value, (dict, SeedRange)) else "seed_list"


Seeds = Annotated[
    Annotated[list[Annotated[int, Field(ge=0)]], Tag("seed_list")]
    | Annotated[SeedRange, Tag("seed_range")]
    | Annotated[AllSeeds, Tag("seed_all")],
    Discriminator(_seed_kind),
]


class Arm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: str = Field(min_length=1)  # `<agent>` or `<agent>@<variant>`
    # An inline agent-variant overlay applied after the named variant; same envelope rule (never widens).
    overrides: Variant | None = None
    # Run the definition as committed at this revision (a 40-hex commit sha, or a branch or tag name resolved when
    # a run is submitted) instead of the working tree. The regression gate (6.3) pins both of its arms this way.
    revision: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
    description: str = ""


class TaskSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    family: str
    noise_levels: list[int] = Field(min_length=1)
    seeds: Seeds

    @property
    def all_seeds(self) -> bool:
        return isinstance(self.seeds, AllSeeds)

    def seed_list(self, root: Path | None = None) -> list[int]:
        """The seeds before any split filter. `all` needs the suite (its case count): seeds 0..seed_count-1."""
        if isinstance(self.seeds, AllSeeds):
            try:
                suite = suites.project_suite(self.family, root)
            except suites.SuiteError:
                suite = None
            return list(range(suite.seed_count)) if suite is not None else []
        if isinstance(self.seeds, SeedRange):
            return list(range(self.seeds.start, self.seeds.start + self.seeds.count))
        return list(self.seeds)

    @field_validator("seeds")
    @classmethod
    def _unique_seeds(cls, value: Any) -> Any:
        if isinstance(value, list) and len(set(value)) != len(value):
            raise ValueError("seeds must be unique")
        return value


class ExperimentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["maef.dev/v1alpha1"]
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,62}$")
    question: str = Field(min_length=1)
    # `design: arms` (the default): at least 2 hand-written arms. `design: factorial`: generated from `factors`.
    arms: dict[str, Arm] = Field(default_factory=dict)
    fixed: list[str] = Field(default_factory=list)
    task: TaskSpec
    repeats: int = Field(ge=1)
    # Metric names are only checked for shape here. A name outside the metric registry is an external score, so
    # it is not an error; `lint_experiments` warns about it.
    metrics: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]] = Field(min_length=1)
    budget_per_run: BudgetOverride | None = None
    ceiling_usd: float | None = Field(default=None, gt=0)
    # `one_factor` is the old name of `arms` and means the same.
    design: Literal["arms", "one_factor", "factorial"] = "arms"
    # Only with `design: factorial`: one base agent, factors with levels (each an inline variant overlay), and an
    # optional fraction of two-level factors. `base_overrides` is an overlay every arm shares.
    base: str | None = Field(default=None, min_length=1)
    base_overrides: Variant | None = None
    factors: dict[str, dict[str, Variant]] | None = None
    fraction: str | None = None
    # Held-out splits (maef#450). `split` selects which split(s) the experiment runs on; `splits` gives explicit seed
    # lists that override the hash rule (`splits.split_of`) for this spec. Seeds in no list use the hash rule.
    split: split_rules.Split | list[split_rules.Split] | None = None
    splits: dict[split_rules.Split, list[int]] | None = None
    # Where the project lives, set by `inspect_spec` so `seeds: all` finds the task suite; None: `project_root()`.
    _root: Path | None = PrivateAttr(default=None)

    @field_validator("arms")
    @classmethod
    def _arm_names(cls, value: dict[str, Arm]) -> dict[str, Arm]:
        bad = [n for n in value if not re.fullmatch(_ARM_NAME, n)]
        if bad:
            raise ValueError(f"arm names must match {_ARM_NAME}: {bad}")
        return value

    @model_validator(mode="after")
    def _design(self) -> "ExperimentSpec":
        problems: list[tuple[tuple[str, ...], str]] = []
        if self.design != "factorial":
            extra = [n for n in ("base", "base_overrides", "factors", "fraction") if getattr(self, n) is not None]
            if extra:
                problems.append(((extra[0],), f"{', '.join(extra)} only apply to design: factorial"))
            if len(self.arms) < 2:
                problems.append((("arms",), "at least 2 arms are needed"))
        else:
            problems = factorial.check_shape(self.base, self.factors, self.fraction)
            if not problems and self.factors is not None:
                try:
                    cells = factorial.expand(self.factors, self.base_overrides, self.fraction)
                except ValueError as exc:
                    problems.append((("factors",), str(exc)))
                else:
                    generated = {
                        c.name: Arm(
                            agent=self.base or "", overrides=c.overrides, description=_cell_description(c.levels)
                        )
                        for c in cells
                    }
                    dump = {n: a.model_dump(mode="json") for n, a in self.arms.items()}
                    if self.arms and dump != {n: a.model_dump(mode="json") for n, a in generated.items()}:
                        problems.append((("arms",), "arms are generated for design: factorial; remove `arms`"))
                    else:
                        self.arms = generated
        if problems:
            raise ValidationError.from_exception_data(
                "ExperimentSpec",
                [
                    InitErrorDetails(type="value_error", loc=loc, input=None, ctx={"error": ValueError(message)})
                    for loc, message in problems
                ],
            )
        return self

    def factorial_cells(self) -> dict[str, dict[str, str]]:
        """Arm name -> {factor: level} of a factorial design (empty for `design: arms`)."""
        if self.design != "factorial" or self.factors is None:
            return {}
        return {c.name: c.levels for c in factorial.expand(self.factors, self.base_overrides, self.fraction)}

    def fraction_info(self) -> "factorial.FractionInfo | None":
        """Generators, resolution and aliases of the fraction; None for anything but a fractional factorial."""
        if self.design != "factorial" or self.factors is None or self.fraction is None:
            return None
        return factorial.describe_fraction(list(self.factors), self.fraction)

    @field_validator("metrics")
    @classmethod
    def _unique_metrics(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("metrics must be unique")
        return value

    @field_validator("split")
    @classmethod
    def _split_selection(cls, value: Any) -> Any:
        if isinstance(value, list) and (not value or len(set(value)) != len(value)):
            raise ValueError("split must name each split at most once, and at least one")
        return value

    @field_validator("splits")
    @classmethod
    def _split_shape(cls, value: dict[str, list[int]] | None) -> dict[str, list[int]] | None:
        if value is None:
            return value
        seen: dict[int, str] = {}
        for name, seeds in value.items():
            for seed in seeds:
                if seed in seen and seen[seed] != name:
                    raise ValueError(
                        f"seed {seed} is in both splits {seen[seed]!r} and {name!r}: splits must be disjoint"
                    )
                seen[seed] = name
        return value

    def selected_splits(self) -> tuple[str, ...] | None:
        """The splits `split:` selects (in canonical order), or None when the spec runs every seed."""
        if self.split is None:
            return None
        chosen = [self.split] if isinstance(self.split, str) else self.split
        return tuple(n for n in split_rules.SPLIT_NAMES if n in chosen)

    @property
    def uses_splits(self) -> bool:
        """True when the spec opted in to held-out splits (`split` or `splits` is set)."""
        return self.split is not None or bool(self.splits)

    def split_of(self, seed: int) -> str:
        return split_rules.split_of(self.task.family, seed, self.splits)

    def planned_seeds(self) -> list[int]:
        """The seeds the plan runs. Without `split:` all of `task.seeds`. With it: for a seed list, the listed seeds
        in the selected splits; for `{start, count}`, `count` seeds OF THE SELECTED SPLITS scanning upward from
        `start` (so `count` is the number of seeds run, not the width of the range). `seeds: all` is the suite's
        seeds 0..n-1 filtered the same way as a list: the cases whose seed falls in the chosen splits."""
        selected = self.selected_splits()
        if selected is None:
            return self.task.seed_list(self._root)
        if isinstance(self.task.seeds, SeedRange):
            r = self.task.seeds
            return split_rules.take_seeds(self.task.family, r.start, r.count, selected, self.splits)
        return split_rules.select_seeds(self.task.family, self.task.seed_list(self._root), selected, self.splits)


def _cell_description(levels: dict[str, str]) -> str:
    return ", ".join(f"{f}={lv}" for f, lv in levels.items())


@dataclass(frozen=True)
class SpecError:
    path: str  # dotted YAML path, e.g. `arms.b.agent`
    message: str
    code: str = "invalid"  # `missing_model_profiles`: not an authoring mistake (lint downgrades it)

    def __str__(self) -> str:
        return f"{self.path}: {self.message}" if self.path else self.message


@dataclass(frozen=True)
class ResolvedArm:
    name: str
    agent_ref: str
    definition_digest: str
    profile_digest: str
    sandbox_digest: str | None
    fingerprint: str
    factors: dict[str, Any]
    budget: Budget
    revision: str | None = None


@dataclass
class Validation:
    spec: ExperimentSpec | None
    errors: list[SpecError] = field(default_factory=list)
    arms: list[ResolvedArm] = field(default_factory=list)  # in spec order; complete only when `errors` is empty

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class PlannedRun:
    arm: str
    seed: int
    noise: int
    repeat: int  # 1-based
    split: str  # dev | validation | test, from `ExperimentSpec.split_of`


def _loc_path(loc: tuple[Any, ...]) -> str:
    # Drop the tags of the seeds union (`seed_list`, `seed_range`, `seed_all`): they are not part of the YAML.
    return ".".join(str(p) for p in loc if p not in ("seed_list", "seed_range", "seed_all"))


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def arm_factors(pinned: PinnedDefinition, effective: AgentDefinition, budget: Budget) -> dict[str, Any]:
    """A comparable, JSON-friendly value per factor in `FACTORS`. `pinned` carries the digests of the
    effective definition (the planner re-pins after an arm's overrides)."""
    # Plugin contributions are their own factor: an arm that adds a plugin differs in `plugins`,
    # not in `skills` or `mcp_servers`, so "plugin on/off with everything else fixed" lints clean.
    plugin_skills, plugin_mcp = set(), set()
    for component in pinned.components:
        if component.kind != "plugin":
            continue
        for entry in component.contributes:
            what, _, value = entry.partition(":")
            if what == "skill":
                plugin_skills.add(value)
            elif what == "mcp":
                plugin_mcp.add(value.split("@")[0])
    return {
        "agent": effective.id,
        "instructions": _sha(pinned.files.get(effective.instructions, b"")),
        "skills": sorted([n, _sha(pinned.files.get(n, b""))] for n in effective.skills if n not in plugin_skills),
        "tools": sorted(effective.tools),
        "mcp_servers": sorted(s for s in effective.mcp_servers if s.split("@")[0] not in plugin_mcp),
        "plugins": sorted([c.source, c.digest] for c in pinned.components if c.kind == "plugin"),
        "permissions": effective.permissions.model_dump(mode="json"),
        "model_profile": [effective.runtime.model_profile, pinned.profile_digest],
        "sandbox_profile": [effective.runtime.sandbox_profile, pinned.sandbox_digest],
        "harness": {"name": effective.runtime.harness, "options": effective.runtime.harness_options},
        "runtime_settings": effective.runtime.model_dump(
            mode="json", exclude={"model_profile", "sandbox_profile", "harness", "harness_options"}
        ),
        "budget": budget.model_dump(mode="json"),
    }


def differing_factors(arms: list[ResolvedArm]) -> list[str]:
    """Factor names whose value is not the same in every arm, in `FACTORS` order: what is under test."""
    return [f for f in FACTORS if len({_canonical(a.factors.get(f)) for a in arms}) > 1]


def _fingerprint(pinned: PinnedDefinition, effective: AgentDefinition) -> str:
    """Identity of an arm's effective content. Built from the effective definition and the digests of the
    files and profiles behind it, NOT from `definition_digest`, which also includes the variant name: a
    variant whose overlay changes nothing effective differs from the base only in name, so it counts as
    identical (the comparison would test nothing)."""
    return _sha(
        _canonical(
            {
                "agent": effective.model_dump(mode="json", exclude={"variants"}),
                "files": {n: _sha(d) for n, d in sorted(pinned.files.items())},
                "mcp": {n: _sha(d) for n, d in sorted(pinned.mcp_bytes.items())},
                "profile_digest": pinned.profile_digest,
                "sandbox_digest": pinned.sandbox_digest,
            }
        )
    )


def _check_task(spec: ExperimentSpec, errors: list[SpecError]) -> None:
    root = spec._root
    family = None
    if suites.clashes(spec.task.family, root):
        errors.append(
            SpecError(
                "task.family",
                f"tasks/{spec.task.family} has the id of a built-in task family; rename the suite folder and its id",
            )
        )
    try:
        family = suites.resolve_family(spec.task.family, root)
    except suites.SuiteError as exc:
        errors.append(SpecError("task.family", str(exc)))
        return
    if family is None:
        known = ", ".join(suites.known_family_ids(root))
        errors.append(SpecError("task.family", f"unknown family {spec.task.family!r}; known: {known}"))
    if spec.task.all_seeds and family is not None and not hasattr(family, "seed_count"):
        errors.append(
            SpecError("task.seeds", "`all` needs a task suite from files (tasks/<id>/); this family has none")
        )
        return
    supported = tuple(getattr(family, "noise_levels", (0, 1, 2))) if family is not None else None
    seen: set[int] = set()
    for i, level in enumerate(spec.task.noise_levels):
        if level in seen:
            errors.append(SpecError(f"task.noise_levels.{i}", f"duplicate noise level {level}"))
        seen.add(level)
        if supported is not None and level not in supported:
            errors.append(
                SpecError(
                    f"task.noise_levels.{i}",
                    f"family {spec.task.family} does not support noise level {level}; supported: {list(supported)}",
                )
            )
    if spec.split is not None:
        wanted = spec.task.seeds.count if isinstance(spec.task.seeds, SeedRange) else None
        got = len(spec.planned_seeds())
        if got == 0 or (wanted is not None and got < wanted):
            errors.append(
                SpecError("split", f"only {got} seed(s) fall in split {', '.join(spec.selected_splits() or ())}")
            )
    elif spec.splits:
        known = set(spec.task.seed_list(spec._root))
        for name, seeds in spec.splits.items():
            for i, seed in enumerate(seeds):
                if seed not in known:
                    errors.append(SpecError(f"splits.{name}.{i}", f"seed {seed} is not one of the spec's seeds"))


def _resolve_arm(
    definitions: Definitions, spec: ExperimentSpec, name: str, arm: Arm, errors: list[SpecError]
) -> ResolvedArm | None:
    try:
        pinned = definitions.resolve(arm.agent, revision=arm.revision)
    except ResolveError as exc:
        code = _NO_MODEL_PROFILES if str(exc).startswith("Model profile not found") else "invalid"
        errors.append(SpecError(f"arms.{name}.agent", str(exc), code))
        return None
    if arm.overrides is not None:
        # The same resolution a run of this arm takes, so the planned digest is the run's digest.
        try:
            pinned = definitions.resolve(arm.agent, revision=arm.revision, overrides=arm.overrides)
        except ResolveError as exc:
            errors.append(SpecError(f"arms.{name}.overrides", str(exc)))
            return None
    effective = pinned.agent
    budget = effective_budget(effective.budget, spec.budget_per_run)
    return ResolvedArm(
        name=name,
        agent_ref=arm.agent,
        definition_digest=pinned.definition_digest,
        profile_digest=pinned.profile_digest,
        sandbox_digest=pinned.sandbox_digest,
        fingerprint=_fingerprint(pinned, effective),
        factors=arm_factors(pinned, effective, budget),
        budget=budget,
        revision=arm.revision,
    )


def _differing_fields(a: Any, b: Any, prefix: str = "") -> str:
    """` (field: x vs y; ...)` for every leaf where two factor values differ, so a fairness failure names the
    field (e.g. `model.temperature`), not only the factor. Empty when the values are not mappings."""
    found: list[str] = []

    def walk(x: Any, y: Any, path: str) -> None:
        if x is None and isinstance(y, dict):
            x = {}  # an unset group against a set one: name the fields that are set
        elif y is None and isinstance(x, dict):
            y = {}
        if isinstance(x, dict) and isinstance(y, dict):
            for key in sorted(x.keys() | y.keys()):
                walk(x.get(key), y.get(key), f"{path}.{key}" if path else str(key))
        elif _canonical(x) != _canonical(y):
            found.append(f"{path or 'value'}: {json.dumps(x)} vs {json.dumps(y)}")

    walk(a, b, prefix)
    return f" ({'; '.join(found)})" if found and isinstance(a, dict) else ""


def _check_arms(spec: ExperimentSpec, resolved: list[ResolvedArm], errors: list[SpecError]) -> None:
    for i, a in enumerate(resolved):
        for b in resolved[i + 1 :]:
            if a.fingerprint == b.fingerprint:
                errors.append(
                    SpecError(
                        "arms", f"arms {a.name} and {b.name} are identical: arms must differ in at least one factor"
                    )
                )
    for i, factor in enumerate(spec.fixed):
        if factor not in FACTORS:
            errors.append(SpecError(f"fixed.{i}", f"unknown factor {factor!r}; known: {', '.join(FACTORS)}"))
            continue
        first = resolved[0] if resolved else None
        for other in resolved[1:]:
            if first is not None and _canonical(first.factors[factor]) != _canonical(other.factors[factor]):
                errors.append(
                    SpecError(
                        f"fixed.{i}",
                        f"factor {factor} is fixed but differs between arms {first.name} and {other.name}"
                        + _differing_fields(first.factors[factor], other.factors[factor]),
                    )
                )
                break
    budgets = {a.name: a.budget.model_dump() for a in resolved}
    if len({_canonical(b) for b in budgets.values()}) > 1:
        shown = "; ".join(f"{n}: {b}" for n, b in budgets.items())
        errors.append(
            SpecError(
                "budget_per_run",
                "the budget must be the same for every arm; set budget_per_run at or below the smallest arm budget "
                f"({shown})",
            )
        )


def _changed(a: ResolvedArm, b: ResolvedArm) -> set[str]:
    return {f for f in FACTORS if _canonical(a.factors.get(f)) != _canonical(b.factors.get(f))}


def _check_factorial(
    definitions: Definitions, spec: ExperimentSpec, resolved: list[ResolvedArm], errors: list[SpecError]
) -> None:
    """The arms of a factorial may differ only in what the factor overlays change, and the factors must change
    disjoint sets of `FACTORS` (what `differing_factors` reports), or an effect could not be told from another.

    Each factor level is resolved alone on top of the base (a probe, not a run) and compared with the base
    itself, so this works for fractions too, where no two arms differ in one factor only."""
    if spec.design != "factorial" or spec.factors is None or spec.base is None:
        return
    cells = spec.factorial_cells()
    probes: dict[str, ResolvedArm] = {}
    probe_errors: list[SpecError] = []
    levels = [("base", None), *[(f"{f}.{lv}", ov) for f, lvs in spec.factors.items() for lv, ov in lvs.items()]]
    for label, overlay in levels:
        arm = Arm(agent=spec.base, overrides=factorial.merge_overlays([spec.base_overrides, overlay]))
        found = _resolve_arm(definitions, spec, label, arm, probe_errors)
        if found is not None:
            probes[label] = found
    for err in probe_errors:
        path = err.path.removeprefix("arms.").rsplit(".", 1)[0]
        errors.append(SpecError(f"factors.{path}" if path != "base" else "base", err.message, err.code))
    if probe_errors:
        return
    base = probes["base"]
    changes = {f: set().union(*(_changed(base, probes[f"{f}.{lv}"]) for lv in lvs)) for f, lvs in spec.factors.items()}
    names = list(changes)
    for i, f in enumerate(names):
        for g in names[i + 1 :]:
            shared = [k for k in FACTORS if k in changes[f] and k in changes[g]]
            if shared:
                errors.append(
                    SpecError(
                        f"factors.{g}",
                        f"factors {f} and {g} both change {', '.join(shared)}: two levels of one factor must differ "
                        "only in that factor's overlay, so each factor must change its own part of the agent",
                    )
                )
    for arm in resolved:
        allowed = set().union(*(changes[f] for f in cells[arm.name]))
        extra = sorted(_changed(base, arm) - allowed)
        if extra:
            errors.append(
                SpecError(
                    f"arms.{arm.name}",
                    f"arm differs from the base in {', '.join(extra)}, which none of its factor levels change",
                )
            )


def inspect_spec(spec_or_data: ExperimentSpec | Mapping[str, Any] | Any, definitions: Definitions) -> Validation:
    """Validate and resolve. `errors` is empty when the spec can run; `arms` then holds one `ResolvedArm`
    per arm in spec order."""
    errors: list[SpecError] = []
    if isinstance(spec_or_data, ExperimentSpec):
        spec = spec_or_data
    else:
        try:
            spec = ExperimentSpec.model_validate(spec_or_data)
        except ValidationError as exc:
            return Validation(None, [SpecError(_loc_path(e["loc"]), e["msg"]) for e in exc.errors()])
    spec._root = definitions.repo_root
    _check_task(spec, errors)
    resolved: dict[str, ResolvedArm] = {}
    for name, arm in spec.arms.items():
        try:
            split_ref(arm.agent)
        except VariantError as exc:
            errors.append(SpecError(f"arms.{name}.agent", str(exc)))
            continue
        item = _resolve_arm(definitions, spec, name, arm, errors)
        if item is not None:
            resolved[name] = item
    _check_arms(spec, list(resolved.values()), errors)
    if len(resolved) == len(spec.arms):
        _check_factorial(definitions, spec, list(resolved.values()), errors)
    return Validation(spec, errors, list(resolved.values()) if not errors else [])


def validate_spec(spec_or_data: ExperimentSpec | Mapping[str, Any] | Any, definitions: Definitions) -> list[SpecError]:
    return inspect_spec(spec_or_data, definitions).errors


def load_spec_file(path: Path | str, definitions: Definitions) -> Validation:
    """`inspect_spec` over a YAML file; an unreadable file or bad YAML is a single error with an empty path."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return Validation(None, [SpecError("", f"unreadable or invalid YAML: {type(exc).__name__}")])
    return inspect_spec(data, definitions)


def plan_runs(spec: ExperimentSpec) -> list[PlannedRun]:
    """The Cartesian product seed x noise x repeat x arm, in that order (the arm varies fastest, in spec
    order; repeat is 1-based). Not shuffled: the scheduler decides execution order."""
    return [
        PlannedRun(arm, seed, noise, repeat, spec.split_of(seed))
        for seed in spec.planned_seeds()
        for noise in spec.task.noise_levels
        for repeat in range(1, spec.repeats + 1)
        for arm in spec.arms
    ]


def project_definitions(root: Path | str) -> Definitions:
    """`Definitions` over a project folder (agents/, model-profiles/, sandbox-profiles/, mcp-servers/)."""
    from ..registry import AgentRegistry, McpServerRegistry, ModelProfileRegistry, SandboxProfileRegistry

    root = Path(root)
    return Definitions(
        AgentRegistry(root / "agents"),
        ModelProfileRegistry(root / "model-profiles"),
        SandboxProfileRegistry(root / "sandbox-profiles"),
        McpServerRegistry(root / "mcp-servers"),
        repo_root=root,
    )
