"""Experiments: one YAML file in git defines a controlled comparison between agent arms."""

from .spec import (
    FACTORS,
    ExperimentSpec,
    PlannedRun,
    ResolvedArm,
    SpecError,
    Validation,
    arm_factors,
    differing_factors,
    inspect_spec,
    load_spec_file,
    plan_runs,
    project_definitions,
    validate_spec,
)

__all__ = [
    "FACTORS",
    "ExperimentSpec",
    "PlannedRun",
    "ResolvedArm",
    "SpecError",
    "Validation",
    "arm_factors",
    "differing_factors",
    "inspect_spec",
    "load_spec_file",
    "plan_runs",
    "project_definitions",
    "validate_spec",
]
