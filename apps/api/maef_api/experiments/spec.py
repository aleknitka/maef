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
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, ValidationError, field_validator

from ..bench.families import FAMILIES
from ..definitions import Definitions, PinnedDefinition, ResolveError
from ..gitrepo import safe_relpath
from ..models import VARIANT_NAME_PATTERN, AgentDefinition, Budget, BudgetOverride, Variant
from ..runs import effective_budget
from ..tools import SANDBOXED_TOOLS
from ..variants import VariantError, apply_variant, split_ref

# What an arm is made of. `fixed:` names come from here; `arm_factors` computes the value of each.
FACTORS: dict[str, str] = {
    "agent": "base agent id",
    "instructions": "digest of the instructions file bytes",
    "skills": "skill file names and their digests",
    "tools": "built-in tool names",
    "mcp_servers": "MCP server references",
    "permissions": "agent permissions",
    "model_profile": "model profile id and digest",
    "sandbox_profile": "sandbox profile id and digest",
    "budget": "effective budget after budget_per_run",
}

_ARM_NAME = VARIANT_NAME_PATTERN
_OVERRIDE_NAME = "overrides"  # key of the temporary variant that carries an arm's overrides
_NO_MODEL_PROFILES = "missing_model_profiles"


class SeedRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(ge=0)
    count: int = Field(ge=1)


def _seed_kind(value: Any) -> str:
    return "seed_range" if isinstance(value, (dict, SeedRange)) else "seed_list"


Seeds = Annotated[
    Annotated[list[Annotated[int, Field(ge=0)]], Tag("seed_list")] | Annotated[SeedRange, Tag("seed_range")],
    Discriminator(_seed_kind),
]


class Arm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: str = Field(min_length=1)  # `<agent>` or `<agent>@<variant>`
    # An inline agent-variant overlay applied after the named variant; same envelope rule (never widens).
    overrides: Variant | None = None
    description: str = ""


class TaskSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    family: str
    noise_levels: list[int] = Field(min_length=1)
    seeds: Seeds

    def seed_list(self) -> list[int]:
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
    arms: dict[str, Arm] = Field(min_length=2)
    fixed: list[str] = Field(default_factory=list)
    task: TaskSpec
    repeats: int = Field(ge=1)
    # Metric names are only checked for shape here. A name outside the metric registry is an external score, so
    # it is not an error; `lint_experiments` warns about it.
    metrics: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]] = Field(min_length=1)
    budget_per_run: BudgetOverride | None = None
    ceiling_usd: float | None = Field(default=None, gt=0)
    # `factorial` is part of the schema so files can be written ahead; validation refuses it until built.
    design: Literal["one_factor", "factorial"] = "one_factor"
    splits: dict[str, list[int]] | None = None

    @field_validator("arms")
    @classmethod
    def _arm_names(cls, value: dict[str, Arm]) -> dict[str, Arm]:
        bad = [n for n in value if not re.fullmatch(_ARM_NAME, n)]
        if bad:
            raise ValueError(f"arm names must match {_ARM_NAME}: {bad}")
        return value

    @field_validator("metrics")
    @classmethod
    def _unique_metrics(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("metrics must be unique")
        return value

    @field_validator("splits")
    @classmethod
    def _split_shape(cls, value: dict[str, list[int]] | None) -> dict[str, list[int]] | None:
        if value is None:
            return value
        bad = [n for n in value if not re.fullmatch(_ARM_NAME, n)]
        if bad:
            raise ValueError(f"split names must match {_ARM_NAME}: {bad}")
        seen: dict[int, str] = {}
        for name, seeds in value.items():
            for seed in seeds:
                if seed in seen and seen[seed] != name:
                    raise ValueError(
                        f"seed {seed} is in both splits {seen[seed]!r} and {name!r}: splits must be disjoint"
                    )
                seen[seed] = name
        return value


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
    split: str | None


def _loc_path(loc: tuple[Any, ...]) -> str:
    # Drop the tags of the seeds union (`seed_list`, `seed_range`): they are not part of the YAML.
    return ".".join(str(p) for p in loc if p not in ("seed_list", "seed_range"))


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def arm_factors(pinned: PinnedDefinition, effective: AgentDefinition, budget: Budget) -> dict[str, Any]:
    """A comparable, JSON-friendly value per factor in `FACTORS`. `pinned` carries the digests of the
    effective definition (the planner re-pins after an arm's overrides)."""
    return {
        "agent": effective.id,
        "instructions": _sha(pinned.files.get(effective.instructions, b"")),
        "skills": sorted([n, _sha(pinned.files.get(n, b""))] for n in effective.skills),
        "tools": sorted(effective.tools),
        "mcp_servers": sorted(effective.mcp_servers),
        "permissions": effective.permissions.model_dump(mode="json"),
        "model_profile": [effective.runtime.model_profile, pinned.profile_digest],
        "sandbox_profile": [effective.runtime.sandbox_profile, pinned.sandbox_digest],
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


def _read_agent_file(definitions: Definitions, agent_id: str, name: str) -> bytes:
    base = (definitions.agents.root / agent_id).resolve()
    try:
        path = base / safe_relpath(name)
        if path.is_symlink() or not path.resolve().is_relative_to(base) or not path.is_file():
            raise ValueError(name)
        return path.read_bytes()
    except (ValueError, OSError):
        raise ResolveError(f"Agent file missing or outside the agent directory: {name}") from None


def _apply_overrides(
    definitions: Definitions, pinned: PinnedDefinition, overrides: Variant
) -> tuple[AgentDefinition, PinnedDefinition]:
    """Apply the inline overlay with the normal variant rules (reusing `apply_variant`, so the envelope
    check is the same) and re-pin what it may have changed: files, model profile, sandbox profile."""
    carrier = pinned.agent.model_copy(update={"variants": {_OVERRIDE_NAME: overrides}})
    effective = apply_variant(carrier, _OVERRIDE_NAME)
    files = {n: _read_agent_file(definitions, effective.id, n) for n in (effective.instructions, *effective.skills)}
    _, _, profile_digest = definitions.resolve_profile(effective.runtime.model_profile)

    _, sandbox_digest = definitions._pin_sandbox(  # same pinning rules as `resolve`
        effective.runtime.sandbox_profile, required=any(t in SANDBOXED_TOOLS for t in effective.tools)
    )
    repinned = pinned.model_copy(
        update={
            "agent": effective,
            "files": files,
            "profile_digest": profile_digest,
            "sandbox_digest": sandbox_digest,
        }
    )
    return effective, repinned


def _check_task(spec: ExperimentSpec, errors: list[SpecError]) -> None:
    family = FAMILIES.get(spec.task.family)
    if family is None:
        errors.append(SpecError("task.family", f"unknown family {spec.task.family!r}; known: {', '.join(FAMILIES)}"))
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
    if spec.design == "factorial":
        errors.append(SpecError("design", "factorial designs are not implemented yet (maef#449)"))
    if spec.splits:
        known = set(spec.task.seed_list())
        for name, seeds in spec.splits.items():
            for i, seed in enumerate(seeds):
                if seed not in known:
                    errors.append(SpecError(f"splits.{name}.{i}", f"seed {seed} is not one of the spec's seeds"))


def _resolve_arm(
    definitions: Definitions, spec: ExperimentSpec, name: str, arm: Arm, errors: list[SpecError]
) -> ResolvedArm | None:
    try:
        pinned = definitions.resolve(arm.agent)
    except ResolveError as exc:
        code = (
            _NO_MODEL_PROFILES
            if str(exc).startswith("Model profile not found") and not definitions.profiles.root.is_dir()
            else "invalid"
        )
        errors.append(SpecError(f"arms.{name}.agent", str(exc), code))
        return None
    effective = pinned.agent
    if arm.overrides is not None:
        try:
            effective, pinned = _apply_overrides(definitions, pinned, arm.overrides)
        except (VariantError, ResolveError) as exc:
            errors.append(SpecError(f"arms.{name}.overrides", str(exc)))
            return None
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
    )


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
                        f"fixed.{i}", f"factor {factor} is fixed but differs between arms {first.name} and {other.name}"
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
    split_of = {seed: name for name, seeds in (spec.splits or {}).items() for seed in seeds}
    return [
        PlannedRun(arm, seed, noise, repeat, split_of.get(seed))
        for seed in spec.task.seed_list()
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
