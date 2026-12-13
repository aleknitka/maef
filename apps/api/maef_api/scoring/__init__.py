"""The metric registry: versioned, code-defined metrics scored from a run's recorded data (phase 4.1).

Importing this package registers the built-in metrics, so `REGISTRY` is always complete once it is imported."""

from . import builtin  # noqa: F401  (registers the v1 metrics)
from .registry import (
    REGISTRY,
    MetricDef,
    NotApplicable,
    RunData,
    ScoreRow,
    all_versions,
    latest,
    list_metrics,
    metric,
    resolve_name,
    score_run,
)

__all__ = [
    "REGISTRY",
    "MetricDef",
    "NotApplicable",
    "RunData",
    "ScoreRow",
    "all_versions",
    "latest",
    "list_metrics",
    "metric",
    "resolve_name",
    "score_run",
]
