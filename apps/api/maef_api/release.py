"""Agent releases (6.1, maef#466): promote a winning arm into a reviewed draft, tag it after the merge, and show
what is released.

The design (AGENTS_AS_CODE, sections 5 and 7) settled promotion as "attach the evidence and move the alias": that is
`maef alias set champion <agent>@<version> --evidence <experiment>`, in aliases.py. This module is the other half -
the git record the criteria also ask for:
- `promote`: the arm's effective definition (variant and overrides applied) goes into a draft branch
  (drafts.py), with release notes under `agents/<name>/RELEASES/vN.md` (extra files, so the definition digest is
  not changed), for a human to merge. A within-noise or worse arm is refused unless forced with a reason, and the
  force is audited in the ledger.
- `tag`: after the merge, `agent/<name>/vN` is created at the commit that introduced the notes, after checking
  that its definition digest equals the promoted one - the tag never points at a different definition.
- `info`: the released versions, their digests and evidence, and whether HEAD still matches.

Interface: `promote`, `tag_release`, `info`, `next_version`. Git access is gitrepo.py, drafts are drafts.py.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from .aliases import check_evidence, load_report
from .drafts import DraftRejected, Drafts
from .experiments import project_definitions
from .experiments.spec import ExperimentSpec
from .gitrepo import GitError, run_git
from .ledger import Ledger

RELEASES = "RELEASES"
DIGEST_LINE = re.compile(r"^- definition digest: ([0-9a-f]{64})$", re.M)
TAG_PREFIX = "agent"
# Project-level files a definition pins: they stay in the project, not in the agent's draft folder.
_PROJECT_PATHS = ("components/", "mcp-servers/")


class ReleaseError(Exception):
    """The arm cannot be promoted, or the release cannot be tagged."""


@dataclass(frozen=True)
class Promotion:
    agent: str
    version: int
    digest: str  # the released definition digest (what the tag must match)
    evidence_digest: str  # the promoted arm's digest, the evidence link
    draft_id: str
    branch: str
    revision: str
    tag: str
    experiment: str
    arm: str
    verdict: str

    def lines(self) -> list[str]:
        return [
            f"promoted {self.agent} v{self.version} from {self.experiment} arm {self.arm} ({self.verdict})",
            f"  digest   {self.digest} (the arm was {self.evidence_digest})",
            f"  draft    {self.draft_id} on {self.branch} (revision {self.revision[:12]})",
            f"  review   maef draft review {self.draft_id}",
            f"  merge it, then: maef agent tag {self.agent}",
        ]


def _tags(root: Path, agent: str) -> list[int]:
    try:
        out = run_git(root, "tag", "-l", f"{TAG_PREFIX}/{agent}/v*").decode()
    except GitError:
        return []
    return sorted(int(m.group(1)) for t in out.split() if (m := re.fullmatch(rf"{TAG_PREFIX}/{agent}/v(\d+)", t)))


def _notes(root: Path, agent: str) -> dict[int, Path]:
    folder = root / "agents" / agent / RELEASES
    return {
        int(m.group(1)): path
        for path in (folder.glob("v*.md") if folder.is_dir() else [])
        if (m := re.fullmatch(r"v(\d+)\.md", path.name))
    }


def next_version(root: Path, agent: str) -> int:
    """One more than the highest release notes file or tag."""
    return max([*_tags(root, agent), *_notes(root, agent), 0]) + 1


def promote(
    root: Path,
    experiment_id: str,
    arm_name: str,
    *,
    ledger: Ledger,
    artifacts,
    force: bool = False,
    reason: str = "",
    actor: str = "",
) -> Promotion:
    """Write the arm's effective definition and release notes into a draft branch, and publish it."""
    if force and not reason:
        raise ReleaseError("--force needs --reason")
    record = ledger.get_experiment(experiment_id)
    if record is None:
        raise ReleaseError(f"unknown experiment: {experiment_id}")
    spec_yaml = ledger.experiment_spec(experiment_id)
    if not spec_yaml:
        raise ReleaseError(f"{experiment_id}: its spec is not in the ledger")
    spec = ExperimentSpec.model_validate(yaml.safe_load(spec_yaml))
    arm = spec.arms.get(arm_name)
    if arm is None:
        raise ReleaseError(f"{experiment_id} has no arm {arm_name!r} (it has: {', '.join(sorted(spec.arms))})")
    report, _report_digest = load_report(ledger, artifacts, experiment_id)
    ok, verdict, detail = check_evidence(report, arm=arm_name)
    if not ok and not force:
        raise ReleaseError(f"arm {arm_name} has no clear win: {verdict}: {detail} (or --force --reason)")
    definitions = project_definitions(root)
    try:
        pinned = definitions.resolve(arm.agent, overrides=arm.overrides)
    except Exception as exc:  # noqa: BLE001  # ResolveError, VariantRefused, PinRefused: one message for the user
        raise ReleaseError(f"cannot resolve arm {arm_name}: {exc}") from None
    drafts = Drafts(root)
    draft = drafts.create(pinned.agent.id)
    under = f"agents/{pinned.agent.id}"
    try:
        for relpath, data in pinned.files.items():
            if relpath.startswith(_PROJECT_PATHS):
                continue  # a component or MCP manifest stays in the project; agent.yaml keeps the reference
            try:
                drafts.write(draft.id, f"{under}/{relpath}", data.decode("utf-8"))
            except UnicodeDecodeError:
                raise ReleaseError(f"{relpath} is not text: a release draft carries text files only") from None
        drafts.write(draft.id, f"{under}/agent.yaml", _agent_yaml(pinned))
        version = next_version(root, pinned.agent.id)
        # The arm's digest names the variant and overlay, so it cannot equal the released (base) definition's.
        # Commit the definition, resolve it from that commit, and record that digest in the notes: the tag
        # matches it, and the arm digest stays as the evidence link.
        drafts.publish(
            draft.id,
            f"Release {pinned.agent.id} v{version}: definition from {experiment_id} arm {arm_name}",
        )
        first = run_git(root, "rev-parse", draft.branch).decode().strip()
        released = definitions.resolve(pinned.agent.id, revision=first)
        notes = _notes_text(version, pinned, released.definition_digest, report, experiment_id, arm_name, verdict)
        drafts.write(draft.id, f"{under}/{RELEASES}/v{version}.md", notes)
        revision = drafts.publish(draft.id, f"Release {pinned.agent.id} v{version}: release notes")
    except (DraftRejected, ReleaseError):
        drafts.discard(draft.id)
        raise
    ledger.audit(
        principal=actor or "unknown",
        action="agent.promote",
        target=f"{pinned.agent.id}/v{version}",
        outcome=f"{experiment_id} arm={arm_name} verdict={verdict} forced={bool(force)}"
        + (f" reason={reason[:60]}" if reason else ""),
        client="maef agent promote",
    )
    return Promotion(
        agent=pinned.agent.id,
        version=version,
        digest=released.definition_digest,
        evidence_digest=pinned.definition_digest,
        draft_id=draft.id,
        branch=draft.branch,
        revision=revision,
        tag=f"{TAG_PREFIX}/{pinned.agent.id}/v{version}",
        experiment=experiment_id,
        arm=arm_name,
        verdict=verdict,
    )


def _agent_yaml(pinned) -> str:
    """The arm's effective definition as agent.yaml: the variant and overlay are baked in, and the variant they
    came from is dropped (re-applying it later would double-apply it)."""
    agent = pinned.agent
    if pinned.variant:
        variants = {k: v for k, v in agent.variants.items() if k != pinned.variant}
        agent = agent.model_copy(update={"variants": variants})
    return yaml.safe_dump(agent.model_dump(mode="json", exclude_none=True), sort_keys=False)


def _notes_text(
    version: int, pinned, release_digest: str, report: dict, experiment_id: str, arm_name: str, verdict: str
) -> str:
    """The release notes: the evidence link and the headline comparison for the arm, in a form `tag_release` reads."""
    comparisons = [c for c in report.get("comparisons") or [] if isinstance(c, dict) and c.get("arm") == arm_name]
    lines = [
        f"# {pinned.agent.id} v{version}",
        "",
        f"- released: {datetime.now(UTC).isoformat(timespec='seconds')}",
        f"- definition digest: {release_digest}",
        f"- evidence: experiment {experiment_id}, arm {arm_name} ({verdict}), arm digest {pinned.definition_digest}",
        f"- tag: {TAG_PREFIX}/{pinned.agent.id}/v{version} "
        f"(created by `maef agent tag {pinned.agent.id}` after the merge)",
        "",
        "## The comparison",
        "",
    ]
    if comparisons:
        for c in comparisons:
            lines.append("- " + (c.get("wording") or f"{c.get('metric')}: {c.get('verdict')}"))
    else:
        lines.append(f"- no comparison for arm {arm_name} in the report")
    return "\n".join(lines) + "\n"


def _notes_digest(path: Path) -> str:
    match = DIGEST_LINE.search(path.read_text(encoding="utf-8"))
    if match is None:
        raise ReleaseError(f"{path}: no definition digest line")
    return match.group(1)


def tag_release(root: Path, agent: str, version: int | None = None) -> list[str]:
    """Create `agent/<name>/vN` at the commit that introduced its notes, after checking the definition digest.

    The tag never points at a commit whose definition differs from the one that was promoted.
    """
    definitions = project_definitions(root)
    notes, tagged = _notes(root, agent), set(_tags(root, agent))
    wanted = [version] if version is not None else sorted(set(notes) - tagged)
    if version is None and not wanted:
        if not notes:
            raise ReleaseError(f"{agent}: no release notes on this branch: promote first, then merge the draft")
        raise ReleaseError(f"{agent}: nothing to tag (every release is tagged)")
    created = []
    for v in wanted:
        path = notes.get(v)
        if path is None:
            raise ReleaseError(f"{agent}: no release notes for v{v}")
        digest = _notes_digest(path)
        rel = path.relative_to(root).as_posix()
        commits = run_git(root, "log", "--diff-filter=A", "--format=%H", "-n", "1", "HEAD", "--", rel).decode().split()
        if not commits:
            raise ReleaseError(f"{agent} v{v}: not merged yet (the notes are not on this branch)")
        revision = commits[0]
        try:
            released = definitions.resolve(agent, revision=revision)
        except Exception as exc:  # noqa: BLE001  # any resolve failure is the same refusal here
            raise ReleaseError(f"{agent} v{v} at {revision[:12]}: cannot resolve: {exc}") from None
        if released.definition_digest != digest:
            raise ReleaseError(
                f"{agent} v{v}: commit {revision[:12]} has definition {released.definition_digest}, "
                f"the release notes say {digest}: refusing to tag"
            )
        tag = f"{TAG_PREFIX}/{agent}/v{v}"
        run_git(root, "tag", *(["-f"] if v in tagged else []), tag, revision)
        created.append(f"{tag} -> {revision[:12]}")
    return created


def info(root: Path, agent: str) -> list[str]:
    """The released versions with their digests and evidence, and the state of HEAD."""
    definitions = project_definitions(root)
    try:
        current = definitions.resolve(agent)
    except Exception as exc:  # noqa: BLE001  # the same message for every resolve failure
        raise ReleaseError(f"cannot resolve {agent}: {exc}") from None
    notes, tags = _notes(root, agent), set(_tags(root, agent))
    lines = [agent, f"  HEAD digest  {current.definition_digest}"]
    if not notes and not tags:
        lines.append("  released     none")
        return lines
    for v in sorted(set(notes) | tags, reverse=True):
        path = notes.get(v)
        digest = _notes_digest(path) if path else "?"
        lines.append(f"  v{v} {'tagged' if v in tags else 'pending (merge, then `maef agent tag`)'}")
        lines.append(f"       digest   {digest}" + ("  = HEAD" if digest == current.definition_digest else ""))
        if path:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith(("- evidence:", "- released:")):
                    lines.append(f"       {line[2:]}")
    return lines
