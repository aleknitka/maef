"""Served-model consistency: what the provider said served each turn, and whether it stayed the same.

Rule (documented in CONTRACTS.md): only turns whose `model.response` event carries a `served` object count.
The compared fields are model_id, provider and system_fingerprint (`route` is recorded but never compared).
A field is compared only when every counting turn reported it; a field missing on some counting turns can
never cause a disagreement, because absence is not evidence of a different model. The run is consistent
when every compared field has a single value, inconsistent otherwise, and unknown (None) when no turn reported
anything."""

from collections import Counter

FIELDS = ("model_id", "provider", "system_fingerprint")


def served_summary(served: list[dict]) -> tuple[bool | None, list[dict] | None]:
    """(consistent, values) from the per-turn `served` objects (turns that reported nothing are not passed)."""
    turns = [s for s in served if any(s.get(f) is not None for f in FIELDS)]
    if not turns:
        return None, None
    comparable = [f for f in FIELDS if all(t.get(f) is not None for t in turns)]
    consistent = all(len({t[f] for t in turns}) == 1 for f in comparable)
    counts = Counter(tuple(t.get(f) for f in FIELDS) for t in turns)
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], tuple(v or "" for v in kv[0])))
    values = [{**dict(zip(FIELDS, key, strict=True)), "count": n} for key, n in ordered]
    return consistent, values
