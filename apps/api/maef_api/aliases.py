"""Aliases with evidence (A.6, maef#480): movable pointers to artifact versions, moved only with a reason.

An alias is a registry tag `alias.<name>` in an artifact's repository, pointing at one immutable manifest:
`@champion`, `@candidate`, or any name the user defines. Versions are digests and never move; aliases do.
- `candidate` moves freely.
- Every other alias moves only with an experiment as evidence: its stored report must show an arm better than
  the baseline beyond noise (`stats.py`'s paired verdict) and no arm worse. `--force --reason` overrides, and
  the reason is recorded.
Each move writes one alias-move record `{alias, from_digest, to_digest, experiment_id, report_digest, verdict,
forced, reason, actor, at}`; the record and the experiment report are attached to the new target as OCI
referrers, and the record is appended to the ledger's audit log, which `alias history` reads.

Interface: `alias_tag`, `check_evidence`, `move`, `read_alias`, `history`. Code for the registry half is in
oci.py; the design is docs/AGENTS_AS_CODE.md section 5.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import oci
from .ledger import Ledger
from .oci import Reference, RegistryClient

FREE_ALIASES = ("candidate",)
ALIAS_PREFIX = "alias."
MOVE_ARTIFACT_TYPE = "application/vnd.maef.alias-move.v1+json"
REPORT_ARTIFACT_TYPE = "application/vnd.maef.experiment-report.v1+json"


class AliasError(ValueError):
    """An alias cannot be moved: no evidence, a bad name, or a registry that does not hold the target."""


def alias_tag(name: str) -> str:
    """`champion` -> `alias.champion` (the registry tag)."""
    if not name or not all(part.isalnum() or part in "-_." for part in name):
        raise AliasError(f"{name!r} is not an alias name (letters, digits, - _ .)")
    return ALIAS_PREFIX + name


def read_alias(client: RegistryClient, repository: str, name: str) -> str:
    """The manifest digest the alias points at, or '' when it is unset."""
    try:
        _, digest = client.manifest(repository, alias_tag(name))
    except oci.OciHTTPError as exc:
        if exc.status == 404:
            return ""
        raise
    return digest


def load_report(ledger: Ledger, artifacts, experiment_id: str) -> tuple[dict[str, Any], str]:
    """(the newest stored JSON report of an experiment, its content digest). AliasError when there is none."""
    stored = ledger.latest_experiment_report(experiment_id, "json")
    if stored is None:
        raise AliasError(f"experiment {experiment_id} has no stored json report")
    return json.loads(artifacts.read(stored["digest"])), stored.get("content_digest") or stored["digest"]


# --- evidence ---


def check_evidence(report: Mapping[str, Any], *, arm: str | None = None) -> tuple[bool, str, str]:
    """(ok, verdict, detail) from a stored experiment report.

    ok requires a finished experiment, at least one comparison whose verdict is `better` (for `arm`, when
    given), and none whose verdict is `worse`. The report's arms are names, not digests, so tying an arm to
    the digest being promoted is the operator's job (`--arm`).
    """
    status = report.get("status")
    if status not in ("finished", "stopped"):
        return False, "not_finished", f"the experiment is {status or 'unknown'}, not finished"
    comparisons = [c for c in report.get("comparisons") or [] if isinstance(c, dict)]
    if arm is not None:
        comparisons = [c for c in comparisons if c.get("arm") == arm]
        if not comparisons:
            return False, "no_arm", f"the report has no comparison for arm {arm!r}"
    better = [c for c in comparisons if c.get("verdict") == "better"]
    worse = [c for c in comparisons if c.get("verdict") == "worse"]

    def wording(c: Mapping[str, Any]) -> str:
        return str(
            c.get("wording") or f"{c.get('arm')} vs {c.get('baseline')} on {c.get('metric')}: {c.get('verdict')}"
        )

    if worse:
        return False, "worse", "an arm is worse than the baseline: " + "; ".join(wording(c) for c in worse)
    if better:
        return True, "better", "; ".join(wording(c) for c in better)
    if any(c.get("verdict") == "within_noise" for c in comparisons):
        return False, "within_noise", "every comparison is within noise"
    return False, "no_evidence", "no comparison in the report is better beyond noise"


# --- moving an alias ---


@dataclass(frozen=True)
class Move:
    agent: str
    alias: str
    repository: str
    from_digest: str
    to_digest: str
    experiment_id: str
    report_digest: str
    verdict: str
    forced: bool
    reason: str
    actor: str
    at: str

    def record(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "from_digest": self.from_digest,
            "to_digest": self.to_digest,
            "experiment_id": self.experiment_id,
            "report_digest": self.report_digest,
            "verdict": self.verdict,
            "forced": self.forced,
            "reason": self.reason,
            "actor": self.actor,
            "at": self.at,
            "repository": self.repository,
            "agent": self.agent,
        }


def move(
    *,
    agent: str,
    alias: str,
    target: Reference,
    experiment_id: str,
    report: Mapping[str, Any],
    report_digest: str,
    client: RegistryClient,
    ledger: Ledger,
    arm: str | None = None,
    force: bool = False,
    reason: str = "",
    actor: str = "",
) -> Move:
    """Move `alias` to `target`, recording the experiment as evidence.

    Refused (AliasError) when the target tag does not exist, or when the alias is not free and the report shows
    no clear win, unless `force` and `reason`. The report and the move record are attached to the target as
    referrers first, then the alias tag is moved, then the move is audited.
    """
    alias_tag(alias)  # validates the name
    if force and not reason:
        raise AliasError("--force needs --reason")
    verdict = "free"
    if alias not in FREE_ALIASES:
        ok, verdict, detail = check_evidence(report, arm=arm)
        if not ok and not force:
            raise AliasError(f"@{alias} needs evidence: {verdict}: {detail} (or --force --reason)")
    target_manifest, target_digest = client.manifest(target.repository, target.reference)
    current = read_alias(client, target.repository, alias)
    if current == target_digest and not force:
        raise AliasError(f"@{alias} already points at {target_digest}")
    moved = Move(
        agent=agent,
        alias=alias,
        repository=target.repository,
        from_digest=current,
        to_digest=target_digest,
        experiment_id=experiment_id,
        report_digest=report_digest,
        verdict=verdict,
        forced=bool(force),
        reason=reason,
        actor=actor,
        at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    oci.attach(
        client,
        target,
        REPORT_ARTIFACT_TYPE,
        REPORT_ARTIFACT_TYPE,
        "experiment-report.json",
        oci.canonical_json(report),
        kind="experiment-report",
    )
    oci.attach(
        client,
        target,
        MOVE_ARTIFACT_TYPE,
        MOVE_ARTIFACT_TYPE,
        f"alias-move.{alias}.json",
        oci.canonical_json(moved.record()),
        kind="alias-move",
    )
    client.put_manifest(target.repository, alias_tag(alias), target_manifest, oci.MANIFEST_MEDIA_TYPE)
    ledger.record_alias_move(
        agent=agent,
        alias=alias,
        repository=target.repository,
        from_digest=moved.from_digest,
        to_digest=moved.to_digest,
        experiment_id=experiment_id,
        report_digest=report_digest,
        verdict=verdict,
        forced=bool(force),
        reason=reason,
        actor=moved.actor,
    )
    # A short audit line: the full record is in alias_moves and the registry referrer (audit rows are capped).
    ledger.audit(
        principal=moved.actor or "unknown",
        action="alias.move",
        target=f"{agent}@{alias}",
        outcome=f"@{alias} -> {moved.to_digest} exp={experiment_id[:40]} verdict={verdict} forced={bool(force)}",
        client="maef alias",
    )
    return moved


def history(ledger: Ledger, agent: str, alias: str) -> list[dict[str, Any]]:
    """Every move of `agent@alias`, oldest first, from the ledger (the registry keeps the same records)."""
    return ledger.alias_moves(agent, alias)
