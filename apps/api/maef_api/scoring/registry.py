"""The metric registry: `@metric(...)` registers a pure function `(RunData) -> float | None`.

A metric has a name, an integer version, a group, a unit and a direction. Changing what a metric computes means
registering a new version: stored scores of older versions stay as they are, and a rescore writes the new one.
`score_run` scores each metric in isolation, so one failing metric never costs the others.
"""

import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from ..bench import trace
from ..endings import ending_of
from ..models import RunRecord

Group = Literal["outcome", "process", "efficiency", "safety"]
GROUPS: tuple[str, ...] = ("outcome", "process", "efficiency", "safety")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
ERROR_LIMIT = 500

# Tokens of a run for a price: {"input", "output", "cache_read", "cache_write"} -> dollars, or None when unpriceable.
Price = Callable[[dict[str, int]], float | None]


class RegistryError(Exception):
    """A metric was registered wrongly (bad name or version, or a duplicate (name, version))."""


class NotApplicable(Exception):
    """Raised by a metric that has nothing to measure for this run (no transcript, no grade, no model calls, ...).
    `score_run` stores it as `value=None, error=None, note=<the text>`: unlike an error, it is expected, and the
    note says why there is no value. Returning None says the same without a note."""

    def __init__(self, note: str):
        super().__init__(note)
        self.note = note[:ERROR_LIMIT]


INFRASTRUCTURE_LOSS = "infrastructure loss"


@dataclass
class RunData:
    """Everything a metric may read about one run. `transcript` is parsed on first use (see `loader`)."""

    run: RunRecord
    events: list[dict]
    grades: dict[str, dict] = field(default_factory=dict)
    price: Price | None = None
    # Returns the transcript.jsonl text, or None when the run stored none; called at most once, on first use.
    loader: Callable[[], str | None] | None = None
    _rows: list[dict] | None = field(default=None, init=False, repr=False)

    @property
    def transcript(self) -> list[dict]:
        if self._rows is None:
            text = self.loader() if self.loader is not None else None
            self._rows = trace.load(text) if text else []
        return self._rows


@dataclass(frozen=True)
class MetricDef:
    name: str
    version: int
    group: Group
    unit: str
    higher_is_better: bool | None
    description: str
    fn: Callable[[RunData], float | None]
    # An `outcome` metric is not applicable to an infrastructure loss: `score_run` records that without calling fn.
    # Only the retired v1 `success` / `hidden_pass_rate` opt out, so rows stored before the gate stay explained.
    infra_gate: bool = True

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "group": self.group,
            "unit": self.unit,
            "higher_is_better": self.higher_is_better,
            "description": self.description,
        }


@dataclass(frozen=True)
class ScoreRow:
    metric: str
    version: int
    value: float | None
    error: str | None
    scored_at: str
    note: str | None = None  # why a metric is not applicable (see NotApplicable); None otherwise


REGISTRY: dict[tuple[str, int], MetricDef] = {}


def register(definition: MetricDef, registry: dict[tuple[str, int], MetricDef] | None = None) -> MetricDef:
    target = REGISTRY if registry is None else registry
    if not NAME_RE.fullmatch(definition.name):
        raise RegistryError(f"metric name must match {NAME_RE.pattern}: {definition.name!r}")
    if definition.group not in GROUPS:
        raise RegistryError(f"metric group must be one of {GROUPS}: {definition.group!r}")
    if isinstance(definition.version, bool) or not isinstance(definition.version, int) or definition.version < 1:
        raise RegistryError(f"metric version must be an integer from 1: {definition.version!r}")
    key = (definition.name, definition.version)
    if key in target:
        raise RegistryError(f"metric {definition.name} version {definition.version} is already registered")
    target[key] = definition
    return definition


def metric(
    name: str,
    version: int,
    group: Group,
    unit: str,
    higher_is_better: bool | None,
    description: str,
    *,
    registry: dict[tuple[str, int], MetricDef] | None = None,
    infra_gate: bool = True,
):
    """Register the decorated `(RunData) -> float | None` function as `name` at `version`. Returns the function
    unchanged, so it stays callable in tests. `registry` registers into another registry (tests).
    `infra_gate=False` exempts an outcome metric from the infrastructure-loss gate (retired versions only)."""

    def decorate(fn: Callable[[RunData], float | None]) -> Callable[[RunData], float | None]:
        register(MetricDef(name, version, group, unit, higher_is_better, description, fn, infra_gate), registry)
        return fn

    return decorate


def all_versions(name: str, registry: dict[tuple[str, int], MetricDef] | None = None) -> list[MetricDef]:
    """Every registered version of `name`, oldest first."""
    source = REGISTRY if registry is None else registry
    return sorted((m for (n, _), m in source.items() if n == name), key=lambda m: m.version)


def latest(name: str, registry: dict[tuple[str, int], MetricDef] | None = None) -> MetricDef | None:
    versions = all_versions(name, registry)
    return versions[-1] if versions else None


def list_metrics(registry: dict[tuple[str, int], MetricDef] | None = None) -> list[MetricDef]:
    """The latest version of each metric, sorted by group (outcome, process, efficiency, safety) then name."""
    source = REGISTRY if registry is None else registry
    names = {n for n, _ in source}
    found = [m for n in names if (m := latest(n, source)) is not None]
    return sorted(found, key=lambda m: (GROUPS.index(m.group), m.name))


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:ERROR_LIMIT]


def score_run(data: RunData, metrics: Iterable[MetricDef] | None = None) -> list[ScoreRow]:
    """One `ScoreRow` per metric (default: the latest version of every registered metric). A metric that
    raises, or returns something that is not a finite number, gets `value=None` and an `error`; a metric that
    returns None is "not applicable" (value None, no error, no note), and one that raises `NotApplicable(text)`
    is the same with `note=text`. An `outcome` metric is not called at all for an infrastructure loss (the run's
    ending says the platform failed, not the agent): it gets `note="infrastructure loss"`. The other metrics are
    unaffected."""
    chosen = list(list_metrics() if metrics is None else metrics)
    stamp = _now()
    lost = ending_of(data.run.terminal_reason) == "infrastructure"
    rows: list[ScoreRow] = []
    for m in chosen:
        if lost and m.group == "outcome" and m.infra_gate:
            rows.append(ScoreRow(m.name, m.version, None, None, stamp, INFRASTRUCTURE_LOSS))
            continue
        try:
            raw = m.fn(data)
        except NotApplicable as na:
            rows.append(ScoreRow(m.name, m.version, None, None, stamp, na.note))
            continue
        except Exception as exc:  # noqa: BLE001  # isolation: one broken metric must not lose the others
            rows.append(ScoreRow(m.name, m.version, None, _error_text(exc), stamp))
            continue
        if raw is None:
            rows.append(ScoreRow(m.name, m.version, None, None, stamp))
        elif isinstance(raw, bool | int | float) and math.isfinite(float(raw)):
            rows.append(ScoreRow(m.name, m.version, float(raw), None, stamp))
        else:
            rows.append(
                ScoreRow(m.name, m.version, None, _error_text(TypeError(f"not a finite number: {raw!r}")), stamp)
            )
    return rows


# Names older experiment specs use for a registry metric. The report keeps the spec's name and reads the
# registry metric it points to. `tdd_verdict_ok` (v1, phase 4.1) was renamed `test_first` in 4.2: it is no longer
# registered, its stored rows stay in the ledger as they were, and a spec that names it reads `test_first`.
ALIASES = {"success_rate": "success", "tdd_verdict_ok": "test_first"}


def resolve_name(name: str, registry: dict[tuple[str, int], MetricDef] | None = None) -> MetricDef | None:
    """The latest registry metric a spec's metric name stands for (directly or through `ALIASES`), or None."""
    return latest(ALIASES.get(name, name), registry)
