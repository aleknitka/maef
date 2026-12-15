"""Plan, apply and state (A.3, maef#478): an agent setup as infrastructure.

`maef plan` diffs what the project declares now (agent.yaml, components resolved fresh) against what
was published (the ledger's `artifact_state`, and the registry tags when a registry is given), and
prints one line per address - `component/<kind>/<name>` or `agent/<id>`:

    + create   ~ update   - remove   = unchanged

An agent whose components changed lists them (`caused_by`), so a skill edit shows which agents it
affects. Exit codes follow Terraform: 0 when the plan was made, 2 when `--detailed-exitcode` and
something changes, 1 on an error (including a version that exists with different content).

`maef plan -out p.plan` saves the plan; `maef apply p.plan` applies exactly it - and refuses when the
registry changed since planning (a stale plan). Applying pushes the new versions, refreshes
maef.lock and records the state. `maef state list|show` reads what was recorded.

Local: the project's files and, for the registry checks, the registry named with `--repo`. The
registry half is oci.py; the lock is lockfile.py.
"""

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import lockfile, oci
from .components import ComponentError, find_component_dirs, inspect_component, resolve_components
from .definitions import Definitions
from .ledger import Ledger
from .manifest import canonical_json
from .oci import RegistryClient, parse_reference

PLAN_VERSION = 1
PLAN_FILE = "maef.plan.json"
_MARK = {"create": "+", "update": "~", "remove": "-", "unchanged": "=", "conflict": "!"}


class PlanError(Exception):
    """The plan cannot be made or applied: no project, a stale plan, or a registry conflict."""


# --- what the project wants ---


@dataclass(frozen=True)
class Desired:
    """One artifact the project declares: a component or an agent, with the reference it would live at."""

    address: str
    type: str  # component | agent
    kind: str
    name: str
    version: str
    digest: str
    reference: str | None = None
    uses: tuple[str, ...] = ()  # agents: the component addresses they use


def component_address(kind: str, name: str) -> str:
    return f"component/{kind}/{name}"


def desired_artifacts(definitions: Definitions, registry: str | None) -> dict[str, Desired]:
    """Every component and agent the project declares, keyed by address, with registry references.

    Components are resolved fresh (no lock pins): the plan is about what the project says now.
    """
    root = definitions.repo_root.resolve()
    wanted: dict[str, Desired] = {}
    agents: dict[str, dict[str, Any]] = {}
    for _key, agent, variant in lockfile.lockable(definitions.agents.list_agents()):
        try:
            resolved = resolve_components(agent.components, root)
        except ComponentError as exc:
            raise PlanError(f"{agent.id}: {exc}") from None
        uses = []
        for record in resolved.records:
            if record.path is None:
                continue  # outside the project: not publishable
            address = component_address(record.kind, record.name)
            uses.append(address)
            reference = (
                None if registry is None else f"{registry}/components/{record.kind}/{record.name}:{record.version}"
            )
            current = wanted.get(address)
            if current is not None and current.digest != record.digest:
                raise PlanError(
                    f"{address}: two versions in the project ({current.version} and {record.version}); "
                    "a version is immutable - bump one"
                )
            wanted[address] = Desired(
                address, "component", record.kind, record.name, record.version, record.digest, reference
            )
        if variant is None:
            agents[agent.id] = {"agent": agent, "uses": uses}
    for agent_id, info in sorted(agents.items()):
        agent = info["agent"]
        fragment = _fragment({a: wanted[a] for a in info["uses"] if a in wanted})
        raw = (root / "agents" / agent_id / "agent.yaml").read_bytes()
        digest = oci.agent_digest(raw, fragment)
        reference = None if registry is None else f"{registry}/{agent_id}:{agent.version}"
        wanted[f"agent/{agent_id}"] = Desired(
            f"agent/{agent_id}",
            "agent",
            "agent",
            agent_id,
            agent.version,
            digest,
            reference,
            uses=tuple(sorted(set(info["uses"]))),
        )
    return wanted


def _fragment(components: Mapping[str, Desired]) -> bytes:
    """The lock fragment an agent artifact carries: each component's kind, name, version, digest and reference."""
    entries = [
        {
            "kind": c.kind,
            "name": c.name,
            "version": c.version,
            "digest": c.digest,
            "reference": c.reference,
        }
        for _, c in sorted(components.items())
    ]
    return canonical_json({"version": 1, "components": entries})


# --- the plan ---


@dataclass(frozen=True)
class PlanItem:
    address: str
    type: str
    kind: str
    name: str
    version: str
    digest: str
    action: str
    reference: str | None = None
    manifest_digest: str | None = None  # the registry manifest at plan time; None when absent or no registry
    old_version: str | None = None
    old_digest: str | None = None
    uses: tuple[str, ...] = ()
    caused_by: tuple[str, ...] = ()

    def line(self) -> str:
        if self.action == "unchanged":
            return f"= unchanged {self.address} {self.version} {self.digest[:19]}..."
        if self.action == "update" and (self.old_digest, self.old_version) == (self.digest, self.version):
            return f"~ update {self.address} {self.version} {self.digest[:19]}... (publish to {self.reference})"
        old = "-" if self.old_digest is None else f"{self.old_version} {self.old_digest[:19]}..."
        new = "" if self.action == "remove" else f" -> {self.version} {self.digest[:19]}..."
        text = f"{_MARK[self.action]} {self.action} {self.address} {old}{new}"
        if self.caused_by:
            text += f"  (affected by {', '.join(self.caused_by)})"
        return text

    def document(self) -> dict[str, Any]:
        doc = {k: v for k, v in asdict(self).items() if v not in ((), None)}
        for name in ("uses", "caused_by"):  # tuples are lists once saved as JSON
            if name in doc:
                doc[name] = list(doc[name])
        return doc


@dataclass(frozen=True)
class Plan:
    registry: str | None
    items: tuple[PlanItem, ...]
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))

    @property
    def changes(self) -> list[PlanItem]:
        return [i for i in self.items if i.action != "unchanged"]

    @property
    def conflicts(self) -> list[PlanItem]:
        return [i for i in self.items if i.action == "conflict"]

    def render(self) -> list[str]:
        lines = [i.line() for i in self.items]
        changed = [i for i in self.changes if i.action != "conflict"]
        lines.append("")
        if self.conflicts:
            lines.append("A version exists with different content: bump the version. Nothing was applied.")
        elif not changed:
            lines.append("No changes. Your setup matches what was published.")
        else:
            lines.append(f"Plan: {len(changed)} to change. Apply it with: maef apply {PLAN_FILE}")
        return lines

    def document(self) -> dict[str, Any]:
        return {
            "version": PLAN_VERSION,
            "created_at": self.created_at,
            "registry": self.registry,
            "items": [i.document() for i in self.items],
        }


def _registry_state(client: RegistryClient, reference: str | None) -> tuple[str | None, str | None]:
    """(manifest digest, content digest annotation) of a tag, or (None, None) when it is absent."""
    if reference is None:
        return None, None
    parsed = parse_reference(reference)
    try:
        manifest, digest = client.manifest(parsed.repository, parsed.reference)
    except oci.OciHTTPError as exc:
        if exc.status == 404:
            return None, None
        raise
    return digest, json.loads(manifest).get("annotations", {}).get(oci.MAEF_DIGEST)


def build_plan(
    definitions: Definitions,
    ledger: Ledger | None,
    *,
    registry: str | None = None,
    client: RegistryClient | None = None,
) -> Plan:
    """Diff declared against published. With a registry, each tag is read too, and a version that already
    exists there with different content becomes a conflict (exit 1)."""
    if registry is not None and client is None:
        client = RegistryClient(registry.split("/")[0])
    desired = desired_artifacts(definitions, registry)
    state = {row["address"]: row for row in ledger.artifact_state()} if ledger is not None else {}
    changed_components = {a for a, d in desired.items() if d.type == "component" and _changed(d, state.get(a))}
    items: list[PlanItem] = []
    for address, want in sorted(desired.items(), key=lambda kv: (kv[1].type != "component", kv[0])):
        old = state.get(address)
        action = "create" if old is None else "update" if _changed(want, old) else "unchanged"
        manifest_digest = content = None
        if client is not None:
            manifest_digest, content = _registry_state(client, want.reference)
            if content is not None and content != want.digest:
                action = "conflict"
        caused = tuple(sorted(set(want.uses) & changed_components)) if want.type == "agent" else ()
        items.append(
            PlanItem(
                address=address,
                type=want.type,
                kind=want.kind,
                name=want.name,
                version=want.version,
                digest=want.digest,
                action=action,
                reference=want.reference,
                manifest_digest=manifest_digest,
                old_version=old["version"] if old else None,
                old_digest=old["digest"] if old else None,
                uses=want.uses,
                caused_by=caused,
            )
        )
    for address in sorted(set(state) - set(desired)):
        old = state[address]
        items.append(
            PlanItem(
                address=address,
                type="agent" if address.startswith("agent/") else "component",
                kind=old["kind"],
                name=old["name"],
                version=old["version"],
                digest=old["digest"],
                action="remove",
                reference=old["reference"],
                old_version=old["version"],
                old_digest=old["digest"],
            )
        )
    return Plan(registry=registry, items=tuple(items))


def _changed(want: Desired, old: Mapping[str, Any] | None) -> bool:
    """A different digest or version, or - for a registry plan - an artifact recorded at another reference
    (never pushed there, or pushed elsewhere)."""
    if old is None:
        return True
    if (old["digest"], old["version"]) != (want.digest, want.version):
        return True
    return want.reference is not None and old["reference"] != want.reference


def save_plan(plan: Plan, path: Path) -> None:
    path.write_text(json.dumps(plan.document(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_plan(path: Path) -> Plan:
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        if document.get("version") != PLAN_VERSION:
            raise PlanError(f"{path}: not a version {PLAN_VERSION} plan")
        items = tuple(
            PlanItem(**{k: v for k, v in item.items() if k in PlanItem.__dataclass_fields__})
            for item in document["items"]
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PlanError(f"{path}: cannot read the plan ({exc})") from None
    return Plan(registry=document.get("registry"), items=items, created_at=document.get("created_at", ""))


# --- apply ---


def apply_plan(
    plan: Plan,
    definitions: Definitions,
    ledger: Ledger,
    *,
    client: RegistryClient | None = None,
) -> list[str]:
    """Apply exactly `plan`: refuse a stale one, push the new versions, refresh the lock, record the state.

    Returns the lines to print. Raises PlanError before touching anything when the registry changed
    since planning, or when the plan holds a conflict.
    """
    if plan.conflicts:
        raise PlanError(f"{plan.conflicts[0].address} exists in the registry with different content: bump the version")
    if plan.registry is not None and client is None:
        client = RegistryClient(plan.registry.split("/")[0])
    if client is not None:
        for item in plan.items:
            if item.action == "remove" or item.reference is None:
                continue
            current, _content = _registry_state(client, item.reference)
            if current != item.manifest_digest:
                raise PlanError(
                    f"{item.reference} changed since planning ({current or 'absent'} != "
                    f"{item.manifest_digest or 'absent'}): the plan is stale - run `maef plan` again"
                )
    root = definitions.repo_root.resolve()
    by_address = {i.address: i for i in plan.items}
    lines: list[str] = []
    for item in plan.items:
        if item.action not in ("create", "update"):
            continue
        if item.type == "component":
            folder = _component_folder(root, item.kind, item.name, item.version)
            pushed = oci.push_component(folder, item.reference, client=client) if item.reference else None
        else:
            fragment = _fragment({a: _desired(by_address[a]) for a in item.uses if a in by_address})
            artifact, _ = oci.agent_artifact(root / "agents" / item.name, project=root, lock=fragment)
            pushed = None
            if item.reference is not None:
                if client is None:
                    raise PlanError(f"{item.address}: a registry reference without a registry client")
                pushed = oci.push_artifact(client, parse_reference(item.reference), artifact)
        if pushed is not None and pushed.digest != item.digest:
            raise PlanError(f"{item.address}: pushed {pushed.digest}, the plan said {item.digest}")
        ledger.set_artifact_state(
            address=item.address,
            kind=item.kind,
            name=item.name,
            version=item.version,
            digest=item.digest,
            manifest_digest=pushed.manifest_digest if pushed is not None else item.digest,
            reference=str(pushed.reference) if pushed is not None else "local",
        )
        lines.append(f"applied {item.address} {item.version}" + (f" ({pushed.manifest_digest})" if pushed else ""))
    for item in plan.items:
        if item.action == "remove":
            ledger.forget_artifact_state(item.address)
            lines.append(f"removed {item.address} from the state")
    old_lock = lockfile.read_lock(root)
    lock, changes, warnings = lockfile.compute_lock(definitions, old_lock)
    if lockfile.write_lock(root, lock):
        lines.append(f"updated {lockfile.LOCK_FILE} ({len(changes)} change{'s' if len(changes) != 1 else ''})")
    lines += [f"warning: {w}" for w in warnings]
    return lines


def _desired(item: PlanItem) -> Desired:
    return Desired(item.address, item.type, item.kind, item.name, item.version, item.digest, item.reference)


def _component_folder(root: Path, kind: str, name: str, version: str) -> Path:
    for folder in find_component_dirs(root):
        found, problems = inspect_component(folder)
        if found is not None and not problems and (found.kind, found.name, found.version) == (kind, name, version):
            return folder
    raise PlanError(f"component {kind}/{name}@{version} is not in the project any more: the plan is stale")


# --- state ---


def show_state(address: str, ledger: Ledger) -> list[str]:
    """Everything known about one address: digest, registry reference, aliases, experiments and recent runs."""
    rows = ledger.artifact_state(address)
    if not rows:
        raise PlanError(f"{address} is not in the state (see `maef state list`)")
    row = rows[0]
    agent = row["name"] if address.startswith("agent/") else None
    aliases = [f"@{m['alias']} ({m['ts']})" for m in ledger.alias_moves_of_digest(row["digest"])]
    experiments = ledger.experiments_using(agent=agent, digest=row["digest"])
    runs = ledger.runs_using(agent=agent, digest=row["digest"])
    return [
        address,
        f"  version     {row['version']}",
        f"  digest      {row['digest']}",
        f"  manifest    {row['manifest_digest']}",
        f"  reference   {row['reference']}",
        f"  updated     {row['updated_at']}",
        f"  aliases     {', '.join(aliases) if aliases else '-'}",
        f"  experiments {', '.join(experiments) if experiments else '-'}",
        f"  runs        {', '.join(runs) if runs else '-'}",
    ]
