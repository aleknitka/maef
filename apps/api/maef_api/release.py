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

import contextlib
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .aliases import check_evidence, load_report
from .drafts import DraftRejected, Drafts
from .experiments import project_definitions
from .experiments.spec import ExperimentSpec
from .gitrepo import GitError, run_git
from .ledger import Ledger
from .models import AgentDefinition
from .variants import VariantError, apply_overrides, apply_variant

RELEASES = "RELEASES"
DIGEST_LINE = re.compile(r"^- definition digest: ([0-9a-f]{64})$", re.M)
# One line per locked component: reference as written, kind/name, version, content digest.
COMPONENT_LINE = re.compile(r"^- component: (\S+) (\S+) (\S+) (sha256:[0-9a-f]{64})$", re.M)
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
    gate: str = "none (first release)"  # the regression gate evidence recorded in the notes

    def lines(self) -> list[str]:
        out = [
            f"promoted {self.agent} v{self.version} from {self.experiment} arm {self.arm} ({self.verdict})",
            f"  digest   {self.digest} (the arm was {self.evidence_digest})",
            f"  gate     {self.gate}",
            f"  draft    {self.draft_id} on {self.branch} (revision {self.revision[:12]})",
            f"  review   maef draft review {self.draft_id}",
            f"  merge it, then: maef agent tag {self.agent}",
        ]
        if self.gate.startswith("skipped"):
            out.insert(0, "warning: the regression gate was skipped; the release notes say so")
        return out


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
    gate: Callable[[str, Any], Any] | None = None,
    skip_gate: bool = False,
) -> Promotion:
    """Write the arm's effective definition and release notes into a draft branch, and publish it.

    A release over an existing one needs a passing regression gate (6.3): `gate(agent_ref, arm)` returns a
    `gate.GateResult` (evaluating a finished gate experiment, or running one now). Without a `gate` the promotion is
    refused, unless `skip_gate`, which is recorded in the notes as skipped. A first release is not gated."""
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
        pinned = definitions.resolve(arm.agent, revision=arm.revision, overrides=arm.overrides)
    except Exception as exc:  # noqa: BLE001  # ResolveError, VariantRefused, PinRefused: one message for the user
        raise ReleaseError(f"cannot resolve arm {arm_name}: {exc}") from None
    gate_line = "none (first release)"
    if next_version(root, pinned.agent.id) > 1:
        gate_line = _check_gate(definitions, pinned, arm, gate, skip_gate)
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
        drafts.write(draft.id, f"{under}/agent.yaml", _agent_yaml(pinned, arm.overrides))
        if pinned.components:
            drafts.relock(draft.id)  # maef.lock goes in the commit: a revision resolves each component by its digest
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
        if pinned.components and (differs := _effective_differences(pinned, released)):
            raise ReleaseError(
                f"{', '.join(differs)} differ between the arm and the release: the release would not be the "
                "agent that was tested; move the edit into the component (new version) or into agent.yaml, "
                "then re-run"
            )
        notes = _notes_text(
            version,
            pinned,
            released.definition_digest,
            report,
            experiment_id,
            arm_name,
            verdict,
            gate_line,
            released.components,
        )
        drafts.write(draft.id, f"{under}/{RELEASES}/v{version}.md", notes)
        revision = drafts.publish(draft.id, f"Release {pinned.agent.id} v{version}: release notes")
    except (DraftRejected, ReleaseError):
        drafts.discard(draft.id)
        with contextlib.suppress(GitError):  # a half-made release commit may be on the branch: drop it
            run_git(root, "branch", "-D", draft.branch)
        raise
    ledger.audit(
        principal=actor or "unknown",
        action="agent.promote",
        target=f"{pinned.agent.id}/v{version}",
        outcome=f"{experiment_id} arm={arm_name} verdict={verdict} forced={bool(force)} gate={gate_line[:80]}"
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
        gate=gate_line,
    )


def _effective_differences(tested, released) -> list[str]:
    """What differs between the arm's effective definition and the released one, apart from naming (the variant
    and the `variants` table): the agent's fields, the pinned files, MCP manifests and the model and sandbox
    profiles."""
    skip = {"variants"}
    a = tested.agent.model_dump(mode="json")
    b = released.agent.model_dump(mode="json")
    out = [f"agent.{k}" for k in sorted(set(a) | set(b)) if k not in skip and a.get(k) != b.get(k)]
    if tested.instructions != released.instructions:
        out.append("instructions")
    digest = lambda files: {n: hashlib.sha256(d).hexdigest() for n, d in files.items()}  # noqa: E731
    if digest(tested.files) != digest(released.files):
        out.append("files")
    if digest(tested.mcp_bytes) != digest(released.mcp_bytes):
        out.append("mcp servers")
    if tested.profile_digest != released.profile_digest:
        out.append("model profile")
    if tested.sandbox_digest != released.sandbox_digest:
        out.append("sandbox profile")
    return out


def _check_gate(definitions, pinned, arm, gate, skip_gate: bool) -> str:
    """The gate evidence line for a release over an existing one, or ReleaseError. The gate must have tested the
    definition being promoted, not another."""
    from . import gate as gate_mod

    agent = pinned.agent.id
    if skip_gate:
        return "skipped (--skip-gate)"
    if gate is None:
        raise ReleaseError(
            f"{agent} already has a release: a new one needs a passing regression gate. Give --gate-experiment ID "
            f"(from `maef agent gate {agent} --candidate REV`), or run the gate now (it asks first), "
            "or --skip-gate (recorded in the release notes)"
        )
    try:
        result = gate(arm.agent, arm)
    except gate_mod.GateError as exc:
        raise ReleaseError(f"regression gate: {exc}") from None
    if result.agent.split("@")[0] != agent:
        raise ReleaseError(f"the gate experiment {result.experiment_id} gates {result.agent}, not {agent}")
    if result.spec is None or not gate_mod.same_definition(definitions, result.spec, pinned):
        raise ReleaseError(
            f"the gate experiment {result.experiment_id} tested a different definition than the arm being promoted "
            "(commit the arm's definition, then gate that revision)"
        )
    if not result.passed:
        raise ReleaseError("the regression gate did not pass, so nothing was promoted:\n" + "\n".join(result.lines()))
    return f"passed ({result.summary()})"


def _agent_yaml(pinned, overrides=None) -> str:
    """The arm's effective definition as agent.yaml: the variant and overlay are baked in, and the variant they
    came from is dropped (re-applying it later would double-apply it). An agent with components keeps its
    `components:` list, not what they added (a resolve adds that again): the variant and overlay are applied to the
    definition as written."""
    agent = pinned.agent
    if pinned.components:
        try:
            declared = AgentDefinition.model_validate(yaml.safe_load(pinned.definition_bytes))
            agent = apply_overrides(apply_variant(declared, pinned.variant), overrides)
        except (VariantError, ValueError) as exc:
            raise ReleaseError(
                f"cannot bake the arm's variant into the components agent: {exc}: the release would not be the "
                "agent that was tested; move the edit into the component (new version) or into agent.yaml, "
                "then re-run"
            ) from None
    if pinned.variant:
        variants = {k: v for k, v in agent.variants.items() if k != pinned.variant}
        agent = agent.model_copy(update={"variants": variants})
    return yaml.safe_dump(agent.model_dump(mode="json", exclude_none=True), sort_keys=False)


def _notes_text(
    version: int,
    pinned,
    release_digest: str,
    report: dict,
    experiment_id: str,
    arm_name: str,
    verdict: str,
    gate_line: str = "none (first release)",
    components=(),
) -> str:
    """The release notes: the evidence link and the headline comparison for the arm, in a form `tag_release` reads."""
    comparisons = [c for c in report.get("comparisons") or [] if isinstance(c, dict) and c.get("arm") == arm_name]
    lines = [
        f"# {pinned.agent.id} v{version}",
        "",
        f"- released: {datetime.now(UTC).isoformat(timespec='seconds')}",
        f"- definition digest: {release_digest}",
        f"- evidence: experiment {experiment_id}, arm {arm_name} ({verdict}), arm digest {pinned.definition_digest}",
        f"- gate: {gate_line}",
        *[f"- component: {c.source} {c.kind}/{c.name} {c.version} {c.digest}" for c in components],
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
        recorded = sorted((m.group(1), m.group(4)) for m in COMPONENT_LINE.finditer(path.read_text(encoding="utf-8")))
        if recorded != sorted((c.source, c.digest) for c in released.components):
            raise ReleaseError(f"{agent} v{v}: the components at {revision[:12]} differ from the release notes")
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
                if line.startswith(("- evidence:", "- released:", "- component:")):
                    lines.append(f"       {line[2:]}")
    return lines
