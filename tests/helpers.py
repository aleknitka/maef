"""Shared test builders. `pinned_for` is the one way tests build a PinnedDefinition: it carries real
agent.yaml bytes and the digest over them, so the worker's re-derivation checks pass on it."""

import hashlib

import yaml

from maef_api.definitions import PinnedDefinition, compute_definition_digest
from maef_api.models import AgentDefinition, ModelEndpointProfile
from maef_api.variants import Variant, apply_overrides, apply_variant, overrides_bytes


def pinned_for(
    agent: AgentDefinition,
    profile: ModelEndpointProfile,
    *,
    variant: str | None = None,
    overrides: Variant | None = None,
    instructions: str = "You are an analyst.",
    files: dict[str, bytes] | None = None,
    definition_bytes: bytes | None = None,
    git_rev: str | None = "abc",
    dirty: bool = False,
    **extra,
) -> PinnedDefinition:
    """Pin `agent` as the BASE agent.yaml (its yaml dump, unless `definition_bytes` is given), then pin its
    effective form: `variant` and the inline `overrides` applied in that order, as `Definitions.resolve` does.
    `extra` goes to PinnedDefinition (sandbox, mcp_servers, mcp_bytes, ...)."""
    raw = definition_bytes if definition_bytes is not None else yaml.safe_dump(agent.model_dump(mode="json")).encode()
    overlay = overrides_bytes(overrides) if overrides is not None else b""
    pinned_files = files or {}
    digest = compute_definition_digest(raw, pinned_files, extra.get("mcp_bytes"), variant, overlay)
    return PinnedDefinition(
        agent=apply_overrides(apply_variant(agent, variant), overrides),
        profile=profile,
        instructions=instructions,
        files=pinned_files,
        definition_bytes=raw,
        variant=variant,
        overrides_bytes=overlay,
        git_rev=git_rev,
        dirty=dirty,
        definition_digest=digest,
        profile_digest=hashlib.sha256(profile.model_dump_json().encode()).hexdigest(),
        **extra,
    )


def repin(pinned: PinnedDefinition, agent: AgentDefinition | None = None, **update) -> PinnedDefinition:
    """`pinned` with another base agent and/or other fields (`files`, `sandbox`, ...), re-pinned consistently:
    the new agent.yaml bytes and the digest over them are rebuilt, so the result still passes the worker's checks."""
    fields = {
        "instructions": pinned.instructions,
        "files": pinned.files,
        "git_rev": pinned.git_rev,
        "dirty": pinned.dirty,
        "sandbox": pinned.sandbox,
        "sandbox_digest": pinned.sandbox_digest,
        "mcp_servers": pinned.mcp_servers,
        "mcp_bytes": pinned.mcp_bytes,
        **update,
    }
    return pinned_for(agent or pinned.agent, pinned.profile, **fields)
