"""maef.lock: component references resolved to exact digests (A.2, maef#476).

The lock sits at the project root. It is canonical JSON (sorted keys, two-space indent, one trailing newline), so
writing it twice gives the same bytes and a change is a small diff. For every agent that declares `components`, and
for each of its variants, it records the components as resolved (kind, name, version, digest, local source), the sandbox
image the sandbox profile names, the hash of the declaration the entry was made from, and the `definition_digest`
at the first lock (the one-time mapping from the old identity to the new one, kept on later locks).

Local only: reads the project's files, no network. See docs/COMPONENTS.md and packages/contracts/CONTRACTS.md.
"""

import hashlib
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .components import ComponentError, ComponentIndex, PinMismatch, resolve_components, resolve_ref
from .definitions import Definitions, PinRefused, ResolveError
from .manifest import canonical_json
from .models import AgentDefinition
from .variants import VariantError, apply_variant, split_ref

LOCK_FILE = "maef.lock"
LOCK_VERSION = 1
NO_LOCK_ENV = "MAEF_NO_LOCK"
MAX_LOCK_BYTES = 8 * 1024 * 1024
_HINT = "run `maef lock` (dev only: --no-lock or MAEF_NO_LOCK=1 skips the lock)"


class LockError(Exception):
    """The lock does not allow this run: `code` is `lock_missing` or `lock_stale`."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def unlocked_by_env() -> bool:
    return os.environ.get(NO_LOCK_ENV) == "1"


# --- the file ---


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LockSource(_Strict):
    """Where a component was read from. `local`: a project-relative folder. `oci` is reserved for the registry (A.4)."""

    type: Literal["local", "oci"] = "local"
    path: str | None = None
    oci: str | None = Field(default=None, description="Reserved for A.4; always absent for now.")


class LockedComponent(_Strict):
    kind: str
    name: str
    ref: str  # the reference as declared in agent.yaml
    version: str
    digest: str
    source: LockSource


class LockedSandbox(_Strict):
    profile: str
    digest: str | None  # sha256 of the sandbox profile; None when the agent needs none and none was found
    image: str | None


class LockedEntry(_Strict):
    declaration: str  # sha256 of the agent (or variant) declaration the entry was made from
    # The definition_digest at the first lock (old identity); kept on later locks. None while the entry cannot be
    # fully pinned (for example the model profile of a variant is not on this host); filled by a later `maef lock`.
    definition_digest: str | None
    components: list[LockedComponent]
    sandbox: LockedSandbox


class Lockfile(_Strict):
    version: Literal[1] = 1
    agents: dict[str, LockedEntry] = Field(default_factory=dict)  # `agent` or `agent@variant`


def dump(lock: Lockfile) -> bytes:
    return (json.dumps(lock.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def lock_path(root: Path) -> Path:
    return Path(root).resolve() / LOCK_FILE


def read_lock(root: Path) -> Lockfile | None:
    """The project's lock, or None when there is none. LockError (lock_stale) when it cannot be read."""
    path = lock_path(root)
    if path.is_symlink():
        raise LockError("lock_stale", f"{LOCK_FILE} is a symlink; {_HINT}")
    if not path.exists():
        return None
    try:
        if not path.is_file() or path.stat().st_size > MAX_LOCK_BYTES:
            raise ValueError("not a regular file, or too large")
        return Lockfile.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError) as exc:  # ValidationError and JSON errors are ValueErrors
        first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        raise LockError("lock_stale", f"{LOCK_FILE} is unreadable or invalid ({first}); {_HINT}") from None


def write_lock(root: Path, lock: Lockfile) -> bool:
    """Write the lock if its bytes differ; True when the file changed."""
    path = lock_path(root)
    data = dump(lock)
    if path.is_file() and not path.is_symlink() and path.read_bytes() == data:
        return False
    tmp = path.with_name(LOCK_FILE + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return True


# --- what is lockable ---


def declaration_hash(agent: AgentDefinition, variant: str | None) -> str:
    """sha256 of the declaration as written, with the variant applied but before components are: it changes when the
    agent's (or variant's) own settings or its `components` list change."""
    try:
        effective = apply_variant(agent, variant)
    except VariantError:
        effective = agent
    return "sha256:" + hashlib.sha256(canonical_json(effective.model_dump(mode="json"))).hexdigest()


def lock_key(agent_id: str, variant: str | None) -> str:
    return agent_id if variant is None else f"{agent_id}@{variant}"


def _valid_variant(agent: AgentDefinition, variant: str) -> bool:
    """A variant that is invalid (it widens the base agent, say) cannot run, so it is not locked."""
    try:
        apply_variant(agent, variant)
    except VariantError:
        return False
    return True


def lockable(agents: Iterable[AgentDefinition]) -> list[tuple[str, AgentDefinition, str | None]]:
    """(key, base agent, variant) for every agent that declares components, and each of its valid variants, sorted."""
    out = []
    for agent in agents:
        if agent.components:
            out.append((lock_key(agent.id, None), agent, None))
            out += [(lock_key(agent.id, v), agent, v) for v in sorted(agent.variants) if _valid_variant(agent, v)]
    return sorted(out, key=lambda t: t[0])


# --- enforcement ---


def pins_for(root: Path, agent: AgentDefinition, variant: str | None) -> dict[str, str]:
    """Declared reference -> locked digest for an agent that declares components, or LockError (`lock_missing`,
    `lock_stale`) when the lock does not cover it as declared now. The content itself is checked when the
    components are resolved against these pins (`Definitions.resolve(..., pins=...)`)."""
    key = lock_key(agent.id, variant)
    lock = read_lock(root)
    if lock is None:
        raise LockError("lock_missing", f"{LOCK_FILE} is missing, and {key} declares components; {_HINT}")
    entry = lock.agents.get(key)
    if entry is None:
        raise LockError("lock_missing", f"{key} is not in {LOCK_FILE}; {_HINT}")
    if entry.declaration != declaration_hash(agent, variant):
        raise LockError("lock_stale", f"{key} changed since it was locked; {_HINT}")
    pins = {c.ref: c.digest for c in entry.components}
    if sorted(pins) != sorted(agent.components):
        raise LockError("lock_stale", f"the components of {key} differ from {LOCK_FILE}; {_HINT}")
    return pins


def enforce(definitions: Definitions, agent_ref: str) -> dict[str, str] | None:
    """Pins for `agent_ref` ("agent" or "agent@variant"), None when the agent declares no components (no lock
    needed). Raises LockError. An unknown agent or variant is None too: the caller reports it as before."""
    try:
        agent_id, variant = split_ref(agent_ref)
    except VariantError:
        return None
    agent = definitions.agents.get_agent(agent_id)
    if agent is None or not agent.components or (variant is not None and variant not in agent.variants):
        return None
    return pins_for(definitions.repo_root, agent, variant)


# --- locking ---


@dataclass
class Change:
    key: str
    ref: str  # the declared reference
    old: tuple[str, str] | None  # (version, digest)
    new: tuple[str, str] | None

    def render(self) -> str:
        def one(v: tuple[str, str] | None) -> str:
            return "-" if v is None else f"{v[0]} {v[1][:19]}..."

        what = self.ref
        mark = "+" if self.old is None else "-" if self.new is None else "~"
        return f"{mark} {self.key} {what}: {one(self.old)} -> {one(self.new)}"


class LockingError(Exception):
    """A reference cannot be resolved (unknown, an alias, invalid) or an agent cannot be pinned."""


def _locked_components(records, key: str) -> list[LockedComponent]:
    out = []
    for r in records:
        if r.path is None:
            raise LockingError(f"{key}: {r.source} is outside the project and cannot be locked")
        out.append(
            LockedComponent(
                kind=r.kind,
                name=r.name,
                ref=r.source,
                version=r.version,
                digest=r.digest,
                source=LockSource(type="local", path=r.path),
            )
        )
    return out


def compute_lock(
    definitions: Definitions,
    old: Lockfile | None,
    *,
    upgrade: bool = False,
    only: frozenset[str] = frozenset(),
) -> tuple[Lockfile, list[Change], list[str]]:
    """The lock for the project's agents. Only what is missing or changed is resolved again: a reference whose
    locked digest still exists locally keeps its version even when a newer one satisfies the constraint. With
    `upgrade`, the references in `only` (every reference when `only` is empty) move to the newest local version
    that satisfies them. Returns (lock, changes, warnings). Raises LockingError.

    The components decide what a run may use. The definition digest and the sandbox image are recorded when the
    agent can be pinned on this host; when it cannot (no model profile, say) the entry is locked without them and a
    warning says so."""
    root = definitions.repo_root.resolve()
    old_entries = old.agents if old is not None else {}
    declared = {r for _k, a, _v in lockable(definitions.agents.list_agents()) for r in a.components}
    if unknown := sorted(only - declared):
        raise LockingError(f"not a declared component reference: {', '.join(unknown)}")
    index = ComponentIndex(root)
    entries: dict[str, LockedEntry] = {}
    changes: list[Change] = []
    warnings: list[str] = []
    for key, agent, variant in lockable(definitions.agents.list_agents()):
        prev = old_entries.get(key)
        prev_by_ref = {c.ref: c for c in prev.components} if prev else {}
        pins: dict[str, str] = {}
        for ref in agent.components:
            kept = prev_by_ref.get(ref)
            if kept is None or (upgrade and (not only or ref in only)):
                continue
            try:
                resolve_ref(ref, root, index, kept.digest)
            except PinMismatch:
                continue
            pins[ref] = kept.digest
        try:
            cset = resolve_components(agent.components, root, pins)
        except ComponentError as exc:
            raise LockingError(f"{key}: {exc}") from None
        comps = _locked_components(cset.records, key)
        decl = declaration_hash(agent, variant)
        if (
            prev is not None
            and prev.declaration == decl
            and prev.components == comps
            and prev.definition_digest is not None
        ):
            entries[key] = prev
            continue
        try:
            pinned = definitions.resolve(lock_key(agent.id, variant), pins={c.ref: c.digest for c in comps})
        except PinRefused as exc:
            raise LockingError(f"{key}: {exc}") from None
        except ResolveError as exc:  # not pinnable here (a model profile is missing, say): lock the components only
            warnings.append(f"{key}: definition digest and sandbox image not recorded: {exc}")
            pinned = None
        if pinned is not None:
            sandbox = LockedSandbox(
                profile=pinned.agent.runtime.sandbox_profile,
                digest=f"sha256:{pinned.sandbox_digest}" if pinned.sandbox_digest else None,
                image=pinned.sandbox.image if pinned.sandbox is not None else None,
            )
        else:
            sandbox = LockedSandbox(
                profile=apply_variant(agent, variant).runtime.sandbox_profile, digest=None, image=None
            )
        entries[key] = LockedEntry(
            declaration=decl,
            definition_digest=(prev.definition_digest if prev is not None else None)
            or (pinned.definition_digest if pinned is not None else None),
            components=comps,
            sandbox=sandbox,
        )
        changes += _diff(key, prev, entries[key])
    for key in sorted(set(old_entries) - set(entries)):
        changes += [Change(key, c.ref, (c.version, c.digest), None) for c in old_entries[key].components]
    return Lockfile(agents=dict(sorted(entries.items()))), changes, warnings


def _diff(key: str, prev: LockedEntry | None, new: LockedEntry) -> list[Change]:
    old = {c.ref: c for c in prev.components} if prev else {}
    out = []
    if prev is None:
        return [Change(key, c.ref, None, (c.version, c.digest)) for c in new.components]
    for c in new.components:
        before = old.get(c.ref)
        if before is None or (before.version, before.digest) != (c.version, c.digest):
            out.append(
                Change(key, c.ref, None if before is None else (before.version, before.digest), (c.version, c.digest))
            )
    out += [
        Change(key, r, (c.version, c.digest), None) for r, c in old.items() if r not in {n.ref for n in new.components}
    ]
    return out


# --- checking (CI) ---


def check_lock(definitions: Definitions) -> list[str]:
    """What is stale or missing, one line each; empty when the lock is current. Reads agent.yaml files and component
    folders only (no model profiles needed)."""
    root = definitions.repo_root.resolve()
    try:
        lock = read_lock(root)
    except LockError as exc:
        return [exc.message]
    wanted = lockable(definitions.agents.list_agents())
    if lock is None:
        return [f"{LOCK_FILE} is missing"] if wanted else []
    problems = []
    keys = set()
    for key, agent, variant in wanted:
        keys.add(key)
        entry = lock.agents.get(key)
        if entry is None:
            problems.append(f"{key}: not in {LOCK_FILE}")
            continue
        if entry.declaration != declaration_hash(agent, variant):
            problems.append(f"{key}: the declaration changed since it was locked")
            continue
        pins = {c.ref: c.digest for c in entry.components}
        if sorted(pins) != sorted(agent.components):
            problems.append(f"{key}: the components differ from the lock")
            continue
        try:
            resolve_components(agent.components, root, pins)
        except ComponentError as exc:
            problems.append(f"{key}: {exc}")
    problems += [f"{key}: in {LOCK_FILE} but no longer declared" for key in sorted(set(lock.agents) - keys)]
    return problems
