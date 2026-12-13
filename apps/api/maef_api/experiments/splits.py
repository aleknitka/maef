"""Held-out seed splits: tune on `dev`, choose on `validation`, report final claims on `test` (maef#450).

Repeated tuning overfits the task seeds an agent was tuned on, so every seed of a task family belongs to exactly
one split. The default rule is global per family and needs no stored state: the same (family, seed) is in the same
split in every experiment. A spec may override it for its own seeds with explicit lists (`splits:`).

`scores_visible_to_optimiser` is the hook the agent optimiser (maef#459) must read scores through.
"""

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from ..models import ExperimentSlot

Split = Literal["dev", "validation", "test"]
SPLIT_NAMES: tuple[Split, ...] = ("dev", "validation", "test")
DEV_BELOW, VALIDATION_BELOW = 60, 80  # bucket < 60: dev (60%), < 80: validation (20%), else test (20%)
HEADLINE_SPLITS = ("validation", "test")  # the splits a headline comparison may use
SCAN_LIMIT = 1_000_000  # seeds scanned upward from `start` before a `count` is declared unreachable


def bucket_of(family: str, seed: int) -> int:
    return int(hashlib.sha256(f"{family}:{seed}".encode()).hexdigest(), 16) % 100


def split_of(family: str, seed: int, override: Mapping[Any, Sequence[int]] | None = None) -> str:
    """The split of one seed: an explicit list in `override` wins, else the hash rule."""
    for name, seeds in (override or {}).items():
        if seed in seeds:
            return name
    bucket = bucket_of(family, seed)
    return "dev" if bucket < DEV_BELOW else "validation" if bucket < VALIDATION_BELOW else "test"


def select_seeds(
    family: str,
    candidates: Iterable[int],
    selected: Sequence[str],
    override: Mapping[Any, Sequence[int]] | None = None,
) -> list[int]:
    """The candidates that fall in the selected splits, in order."""
    return [s for s in candidates if split_of(family, s, override) in selected]


def take_seeds(
    family: str,
    start: int,
    count: int,
    selected: Sequence[str],
    override: Mapping[Any, Sequence[int]] | None = None,
) -> list[int]:
    """`count` seeds of the selected splits, scanning upward from `start`. Shorter only if the scan limit is hit."""
    found: list[int] = []
    seed = start
    while len(found) < count and seed < start + SCAN_LIMIT:
        if split_of(family, seed, override) in selected:
            found.append(seed)
        seed += 1
    return found


def scores_visible_to_optimiser(slots: Iterable["ExperimentSlot"], scores: Mapping[str, float]) -> dict[str, float]:
    """Only the dev slots' scores: the single view of an experiment the agent optimiser may learn from.

    `scores` maps run id to a score. Validation and test scores are never shown to the optimiser, or the
    held-out splits stop being held out. Wire this into the optimiser loop in maef#459."""
    dev_runs = {s.run_id for s in slots if s.split == "dev" and s.run_id is not None}
    return {run_id: v for run_id, v in scores.items() if run_id in dev_runs}


def unguarded_test_warning(n_test: int, n_all: int) -> str:
    return f"{n_test} of {n_all} seeds are in the held-out test split; this use is recorded. Set `split:` to avoid it"


def counts(split_names: Iterable[str]) -> dict[str, int]:
    """How many of each split, in canonical order (zero counts left out)."""
    names = list(split_names)
    return {n: names.count(n) for n in SPLIT_NAMES if n in names}


def counts_text(split_names: Iterable[str]) -> str:
    return ", ".join(f"{n} {c}" for n, c in counts(split_names).items()) or "none"
