"""Factorial designs: the arms of `design: factorial`, generated from factors and their levels.

A factorial spec names one base agent and a set of factors, each a few levels, each level an inline variant
overlay (the same envelope `Arm.overrides` uses). The arms are the Cartesian product of the levels, or a
regular fraction of it (2^(k-p), two-level factors only). This module only expands and describes a design; the
generated arms go through the same resolution as hand-written ones (see `spec.inspect_spec`).

Arm names are `<factor>-<level>` pairs joined by `--` (`model-a--skills-mode-inline`): arm names are limited
to `[a-z][a-z0-9-]`, so `=`, `,` and `_` are not available. Factor and level names are therefore slugs
without `--`, which keeps every name unique and readable.

Fractions use the standard minimum-aberration generators (Box, Hunter and Hunter; Montgomery's tables),
with the first k-p factors in the file as the full-factorial basis and the later ones set by the generators
(factors are lettered A, B, C ... in file order). The first level of a factor is coded -1 and the second +1.
"""

import itertools
import re
from dataclasses import dataclass
from typing import Any

from ..models import Variant

SLUG = r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$"
MAX_ARM_NAME = 63
_LIST_EDITS = ("skills", "tools", "mcp_servers")  # an edit to one of these is one field, not a map to merge
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

# (k, p) -> generators, each "<generated factor>=<basic factor letters>" (defining word = both sides).
GENERATORS: dict[tuple[int, int], tuple[str, ...]] = {
    (3, 1): ("C=AB",),
    (4, 1): ("D=ABC",),
    (5, 1): ("E=ABCD",),
    (5, 2): ("D=AB", "E=AC"),
    (6, 1): ("F=ABCDE",),
    (6, 2): ("E=ABC", "F=BCD"),
    (6, 3): ("D=AB", "E=AC", "F=BC"),
    (7, 1): ("G=ABCDEF",),
    (7, 2): ("F=ABCD", "G=ABDE"),
    (7, 3): ("E=ABC", "F=BCD", "G=ACD"),
    (7, 4): ("D=AB", "E=AC", "F=BC", "G=ABC"),
}
_ROMAN = {3: "III", 4: "IV", 5: "V", 6: "VI", 7: "VII", 8: "VIII"}


@dataclass(frozen=True)
class Cell:
    """One generated arm: its name, the level of every factor and the merged overlay (None when empty)."""

    name: str
    levels: dict[str, str]
    overrides: Variant | None


@dataclass(frozen=True)
class FractionInfo:
    fraction: str
    k: int
    p: int
    runs: int  # arms in the fraction
    letters: dict[str, str]  # letter -> factor name
    generators: list[str]  # "C=AB", in letters
    defining_relation: list[str]  # "I=ABC", the whole group
    resolution: str  # roman numeral
    alias_sets: list[list[str]]  # groups of effects up to 2-way that cannot be told apart
    clear_effects: list[str]  # effects up to 2-way not confounded with another effect up to 2-way
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "fraction": self.fraction,
            "k": self.k,
            "p": self.p,
            "arms": self.runs,
            "letters": self.letters,
            "generators": self.generators,
            "defining_relation": self.defining_relation,
            "resolution": self.resolution,
            "alias_sets": self.alias_sets,
            "clear_effects": self.clear_effects,
            "note": self.note,
        }

    def render(self) -> str:
        lines = [
            f"fraction {self.fraction}: 2^({self.k}-{self.p}) design, {self.runs} arms, resolution {self.resolution}",
            "factors: " + ", ".join(f"{letter}={name}" for letter, name in self.letters.items()),
            "generators: " + ", ".join(self.generators),
            "defining relation: " + ", ".join(self.defining_relation),
        ]
        if self.alias_sets:
            lines.append("confounded effects (up to 2-way; each line cannot be told apart):")
            lines += [f"  {' = '.join(group)}" for group in self.alias_sets]
        else:
            lines.append("no effects up to 2-way are confounded with each other")
        if self.clear_effects:
            lines.append("clear of other effects up to 2-way: " + ", ".join(self.clear_effects))
        lines.append(self.note)
        return "\n".join(lines)


def parse_fraction(text: str) -> int:
    """`"1/2"` -> 1, `"1/4"` -> 2 ...: p in a 2^(k-p) design. Raises ValueError."""
    m = re.fullmatch(r"1/(\d+)", text.strip())
    if m is None or int(m[1]) < 2 or int(m[1]) & (int(m[1]) - 1):
        raise ValueError(f"fraction must be 1/2, 1/4, 1/8 ... (a power of two), got {text!r}")
    return int(m[1]).bit_length() - 1


def _touched(value: Any, prefix: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    """Dotted paths of the fields an overlay sets. Maps (runtime, permissions, budget) are walked; a list edit
    (skills, tools, mcp_servers) and every plain value are one field."""
    out: set[tuple[str, ...]] = set()
    for key, item in value.items():
        if not prefix and key == "description":
            continue
        path = (*prefix, key)
        if isinstance(item, dict) and not (not prefix and key in _LIST_EDITS):
            out |= _touched(item, path)
        else:
            out.add(path)
    return out


def touched_fields(overlay: Variant | None) -> set[str]:
    """The dotted names of the fields an overlay sets, e.g. `runtime.model_profile`, `skills`."""
    if overlay is None:
        return set()
    data = overlay.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    return {".".join(p) for p in _touched(data)}


def _clash(a: str, b: str) -> bool:
    return a == b or a.startswith(b + ".") or b.startswith(a + ".")


def _deep_merge(into: dict[str, Any], other: dict[str, Any]) -> None:
    for key, item in other.items():
        if key in into and isinstance(into[key], dict) and isinstance(item, dict) and key not in _LIST_EDITS:
            _deep_merge(into[key], item)
        else:
            into[key] = item


def check_overlaps(factors: dict[str, dict[str, Variant]], base_overrides: Variant | None) -> list[str]:
    """Messages for overlays that set the same field although they belong to different factors (or to a factor
    and `base_overrides`). Two levels of one factor may of course set the same field."""
    owners: list[tuple[str, str, str]] = [  # (owner, label, field)
        ("base_overrides", "base_overrides", f) for f in sorted(touched_fields(base_overrides))
    ]
    for fname, levels in factors.items():
        for lname, overlay in levels.items():
            owners += [(f"factor {fname}", f"factors.{fname}.{lname}", f) for f in sorted(touched_fields(overlay))]
    out = []
    for i, (owner_a, label_a, field_a) in enumerate(owners):
        for owner_b, label_b, field_b in owners[i + 1 :]:
            if owner_a != owner_b and _clash(field_a, field_b):
                out.append(
                    f"{label_a} sets {field_a} and {label_b} sets {field_b}: two levels of one factor must differ "
                    "only in that factor's overlay, so no two factors (or a factor and base_overrides) may change "
                    "the same field"
                )
    return out


def merge_overlays(parts: list[Variant | None]) -> Variant | None:
    """One overlay from overlays that set disjoint fields (see `check_overlaps`); None when all are empty."""
    merged: dict[str, Any] = {}
    for overlay in parts:
        if overlay is not None:
            _deep_merge(merged, overlay.model_dump(mode="json", exclude_unset=True, exclude_none=True))
    merged.pop("description", None)  # a level's description is not part of an arm
    return Variant.model_validate(merged) if merged else None


def arm_name(levels: dict[str, str]) -> str:
    return "--".join(f"{factor}-{level}" for factor, level in levels.items())


def _words(k: int, p: int) -> list[frozenset[int]]:
    """The defining words of the standard generators (indices of factors), one per generator."""
    words = []
    for gen in GENERATORS[(k, p)]:
        left, right = gen.split("=")
        words.append(frozenset(LETTERS.index(c) for c in left + right))
    return words


def _group(words: list[frozenset[int]]) -> list[frozenset[int]]:
    """All non-empty products of the generator words (symmetric differences): the defining contrast subgroup."""
    out: set[frozenset[int]] = set()
    for r in range(1, len(words) + 1):
        for combo in itertools.combinations(words, r):
            acc: frozenset[int] = frozenset()
            for w in combo:
                acc = acc ^ w
            out.add(acc)
    return sorted(out, key=lambda w: (len(w), sorted(w)))


def fraction_levels(k: int, p: int) -> list[tuple[int, ...]]:
    """The level index (0 or 1) of every factor in each arm of the 2^(k-p) fraction, first factor slowest."""
    gens = [g.split("=") for g in GENERATORS[(k, p)]]
    rows = []
    for basic in itertools.product((0, 1), repeat=k - p):
        sign = [1 if b else -1 for b in basic]
        extra = []
        for left, right in gens:
            prod = 1
            for c in right:
                idx = LETTERS.index(c)
                if idx != LETTERS.index(left):
                    prod *= sign[idx]
            extra.append(1 if prod > 0 else 0)
        rows.append((*basic, *extra))
    return rows


def describe_fraction(factors: list[str], fraction: str) -> FractionInfo:
    """The generators, resolution and the effects up to 2-way that a fraction confounds. Raises ValueError."""
    p = parse_fraction(fraction)
    k = len(factors)
    if (k, p) not in GENERATORS:
        known = ", ".join(f"2^({a}-{b})" for a, b in sorted(GENERATORS))
        raise ValueError(f"no standard generators for a {fraction} fraction of {k} factors; supported: {known}")
    words = _words(k, p)
    group = _group(words)
    letters: dict[str, str] = {LETTERS[i]: factors[i] for i in range(k)}

    def label(effect: frozenset[int]) -> str:
        return "".join(LETTERS[i] for i in sorted(effect))

    def name(effect: frozenset[int]) -> str:
        return ":".join(factors[i] for i in sorted(effect))

    effects = [frozenset([i]) for i in range(k)] + [frozenset(c) for c in itertools.combinations(range(k), 2)]
    classes: dict[frozenset[frozenset[int]], list[frozenset[int]]] = {}
    for e in effects:
        alias = frozenset({e, *(e ^ w for w in group)})
        classes.setdefault(alias, []).append(e)
    sets, clear = [], []
    for members in classes.values():
        (sets if len(members) > 1 else clear).append(sorted(members, key=lambda x: (len(x), sorted(x))))
    resolution = min(len(w) for w in group)
    return FractionInfo(
        fraction=fraction,
        k=k,
        p=p,
        runs=2 ** (k - p),
        letters=letters,
        generators=list(GENERATORS[(k, p)]),
        defining_relation=[f"I={label(w)}" for w in group],
        resolution=_ROMAN.get(resolution, str(resolution)),
        alias_sets=sorted([[name(e) for e in s] for s in sets]),
        clear_effects=sorted(name(s[0]) for s in clear),
        note="aliases of order 3 and higher are not listed; the generators are the standard minimum-aberration ones",
    )


def check_shape(
    base: str | None, factors: dict[str, dict[str, Variant]] | None, fraction: str | None
) -> list[tuple[tuple[str, ...], str]]:
    """Structural problems of a factorial spec as (path, message) pairs. Empty when it can be expanded."""
    problems: list[tuple[tuple[str, ...], str]] = []
    if not base:
        problems.append((("base",), "design: factorial needs `base`, the agent reference every arm starts from"))
    if not factors:
        problems.append((("factors",), "design: factorial needs `factors`"))
        return problems
    if len(factors) < 2:
        problems.append((("factors",), "a factorial needs at least 2 factors (use design: arms for one)"))
    for fname, levels in factors.items():
        if not re.fullmatch(SLUG, fname) or "--" in fname:
            problems.append((("factors", fname), f"factor names are slugs like `skills-mode`, got {fname!r}"))
        if len(levels) < 2:
            problems.append((("factors", fname), f"factor {fname} needs at least 2 levels"))
        for lname in levels:
            if not re.fullmatch(SLUG, lname) or "--" in lname:
                problems.append((("factors", fname, lname), f"level names are slugs like `inline`, got {lname!r}"))
    if fraction is not None:
        try:
            parse_fraction(fraction)
            wrong = [f for f, levels in factors.items() if len(levels) != 2]
            if wrong:
                problems.append(
                    (("fraction",), f"fraction needs every factor to have exactly 2 levels; not 2 levels: {wrong}")
                )
            elif len(factors) >= 2:
                describe_fraction(list(factors), fraction)
        except ValueError as exc:
            problems.append((("fraction",), str(exc)))
    return problems


def expand(factors: dict[str, dict[str, Variant]], base_overrides: Variant | None, fraction: str | None) -> list[Cell]:
    """The arms: the full Cartesian product (first factor varies slowest), or the fraction. Raises ValueError for
    overlays that touch the same field, or an arm name that is too long. Call `check_shape` first."""
    clashes = check_overlaps(factors, base_overrides)
    if clashes:
        raise ValueError("; ".join(clashes))
    names = list(factors)
    levels = [list(factors[f]) for f in names]
    if fraction is None:
        combos: list[tuple[int, ...]] = list(itertools.product(*(range(len(lv)) for lv in levels)))
    else:
        combos = fraction_levels(len(names), parse_fraction(fraction))
    cells = []
    for combo in combos:
        chosen = {f: levels[i][j] for i, (f, j) in enumerate(zip(names, combo, strict=True))}
        merged = merge_overlays([base_overrides, *(factors[f][lv] for f, lv in chosen.items())])
        name = arm_name(chosen)
        if len(name) > MAX_ARM_NAME:
            raise ValueError(f"generated arm name {name!r} is longer than {MAX_ARM_NAME} characters; shorten the names")
        cells.append(Cell(name, chosen, merged))
    return cells
