"""Agent variants: `agent@variant` selects a named overlay from `variants:` in agent.yaml.

A variant is how an experiment arm is defined without copying the agent folder. `apply_variant`
returns the effective definition; it is what gets pinned, digested and run. The base agent is the
envelope: a variant may narrow the budget, tools, MCP servers and network permission, never widen
them. Instructions, skills and the model and sandbox profiles may change freely, since they are
the factors under test.

Merge rules:
- an unset variant field keeps the base value;
- scalars (`instructions`) replace;
- maps (`runtime`, `permissions`, `budget`) merge field by field; `runtime.model` merges field by field too
  (a field the variant sets replaces the base's, `extra` and `optional` as a whole; null unsets it);
  `runtime.harness` replaces, and `runtime.harness_options` replaces as a whole (`{}` clears them); the result must
  be a known harness with valid options and, for a harness that cannot use MCP servers, none;
- lists (`skills`, `tools`, `mcp_servers`) are replaced by a plain list, or edited with
  `{add: [...], remove: [...]}`: `remove` drops names (each must be present), then `add` appends names
  not already there, keeping order.
"""

import json

from . import harnesses
from .models import _VARIANT_NAME, AgentDefinition, ListChange, ListEdit, ModelSettings, ToolLimits, Variant


class VariantError(ValueError):
    """`code` is `invalid_reference`, `unknown_variant`, `invalid_variant` or `variant_widens`."""

    def __init__(self, code: str, message: str, known: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.known = known or []


def split_ref(ref: str) -> tuple[str, str | None]:
    """'agent@variant' -> ('agent', 'variant'); 'agent' -> ('agent', None)."""
    agent_id, sep, variant = ref.partition("@")
    if not sep:
        return ref, None
    if not agent_id or not _VARIANT_NAME.fullmatch(variant):
        raise VariantError("invalid_reference", f"agent reference must be <agent> or <agent>@<variant>: {ref!r}")
    return agent_id, variant


def _edit(base: list[str], edit: ListEdit | None, field: str) -> list[str]:
    if edit is None:
        return list(base)
    if not isinstance(edit, ListChange):
        return list(edit)
    missing = [n for n in edit.remove if n not in base]
    if missing:
        raise VariantError("invalid_variant", f"{field}: cannot remove what the base does not have: {missing}")
    kept = [n for n in base if n not in edit.remove]
    return list(dict.fromkeys([*kept, *edit.add]))


def _component_identity(ref: str) -> str:
    """`plugin/lint-kit@^1.2` -> `plugin/lint-kit`; a path stays as it is."""
    return ref.split("@", 1)[0]


def _components(agent: AgentDefinition, v: Variant, variant: str) -> list[str]:
    """The variant's component list, with the envelope check: it may drop or re-pin a declared component,
    never bring a new one (that would widen what the base agent can reach)."""
    components = _edit(agent.components, v.components, "components")
    declared = {_component_identity(c) for c in agent.components}
    added = [c for c in components if _component_identity(c) not in declared]
    if added:
        raise VariantError(
            "variant_widens", f"variant {variant!r} adds components the base agent does not declare: {added}"
        )
    return components


def selected_components(agent: AgentDefinition, variant: str | None) -> list[str]:
    """The component references left after the variant's edit - what to resolve before applying it.
    Raises VariantError (unknown_variant, variant_widens)."""
    if variant is None:
        return list(agent.components)
    v = agent.variants.get(variant)
    if v is None:
        known = sorted(agent.variants)
        raise VariantError(
            "unknown_variant",
            f"agent {agent.id} has no variant {variant!r}; known: {', '.join(known) or 'none'}",
            known,
        )
    return _components(agent, v, variant)


def _widening(base: AgentDefinition, v: Variant, tools: list[str], mcp: list[str], network_open: bool) -> list[str]:
    problems = []
    if extra := [t for t in tools if t not in base.tools]:
        problems.append(f"tools not granted by the base agent: {extra}")
    if extra := [m for m in mcp if m not in base.mcp_servers]:
        problems.append(f"MCP servers not granted by the base agent: {extra}")
    if network_open and not base.permissions.network_open:
        problems.append("permissions.network_open is not set on the base agent")
    if v.budget is not None:
        for name in ("max_tokens", "max_duration_seconds", "max_turns"):
            value = getattr(v.budget, name)
            if value is not None and value > getattr(base.budget, name):
                problems.append(f"budget.{name} {value} is above the base agent's {getattr(base.budget, name)}")
    return problems


def apply_variant(agent: AgentDefinition, variant: str | None) -> AgentDefinition:
    """The effective definition. `None` returns `agent` unchanged; a named variant returns the merged
    definition with `variants` emptied (it is a single, final definition)."""
    if variant is None:
        return agent
    v = agent.variants.get(variant)
    if v is None:
        known = sorted(agent.variants)
        raise VariantError(
            "unknown_variant",
            f"agent {agent.id} has no variant {variant!r}; known: {', '.join(known) or 'none'}",
            known,
        )
    tools = _edit(agent.tools, v.tools, "tools")
    mcp = _edit(agent.mcp_servers, v.mcp_servers, "mcp_servers")
    network_open = (
        v.permissions.network_open
        if v.permissions is not None and v.permissions.network_open is not None
        else agent.permissions.network_open
    )
    problems = _widening(agent, v, tools, mcp, network_open)
    if problems:
        raise VariantError("variant_widens", f"variant {variant!r} widens the base agent: " + "; ".join(problems))
    own = v.runtime.model_dump(exclude_none=True, exclude={"model", "tool_limits"}) if v.runtime else {}
    runtime = agent.runtime.model_copy(update=own)
    if v.runtime is not None and v.runtime.model is not None:
        # Field by field: a field the variant sets (null included) wins, one it leaves out keeps the base value.
        merged = {**(agent.runtime.model.model_dump() if agent.runtime.model else {})}
        merged.update(v.runtime.model.model_dump(exclude_unset=True))
        try:
            runtime = runtime.model_copy(update={"model": ModelSettings.model_validate(merged)})
        except ValueError as exc:
            raise VariantError("invalid_variant", f"variant {variant!r}: runtime.model: {exc}") from None
    if v.runtime is not None and v.runtime.tool_limits is not None:
        merged_limits = {**(agent.runtime.tool_limits.model_dump() if agent.runtime.tool_limits else {})}
        merged_limits.update(v.runtime.tool_limits.model_dump(exclude_unset=True))
        runtime = runtime.model_copy(update={"tool_limits": ToolLimits.model_validate(merged_limits)})
    changes_harness = v.runtime is not None and (v.runtime.harness is not None or v.runtime.harness_options is not None)
    # model_copy does not validate: the effective harness and its options are checked as a whole.
    if changes_harness and (found := harnesses.problems(runtime.harness, runtime.harness_options, mcp)):
        raise VariantError("invalid_variant", f"variant {variant!r}: runtime: " + "; ".join(found))
    budget = agent.budget.model_copy(update=(v.budget.model_dump(exclude_none=True) if v.budget else {}))
    components = _components(agent, v, variant)
    return agent.model_copy(
        update={
            "instructions": v.instructions if v.instructions is not None else agent.instructions,
            "skills": _edit(agent.skills, v.skills, "skills"),
            "tools": tools,
            "mcp_servers": mcp,
            "components": components,
            "permissions": agent.permissions.model_copy(update={"network_open": network_open}),
            "runtime": runtime,
            "budget": budget,
            "variants": {},
        }
    )


OVERRIDE_NAME = "overrides"  # key of the temporary variant that carries an inline overlay


def apply_overrides(agent: AgentDefinition, overrides: Variant | None) -> AgentDefinition:
    """Apply an inline overlay (an experiment arm's `overrides`) on top of `agent`, with the normal variant
    rules, so the envelope check is the same one: it never widens the agent. `None` returns `agent`."""
    if overrides is None:
        return agent
    carrier = agent.model_copy(update={"variants": {OVERRIDE_NAME: overrides}})
    return apply_variant(carrier, OVERRIDE_NAME)


def overrides_bytes(overrides: Variant) -> bytes:
    """The overlay as canonical JSON (sorted keys, no spaces, fields the author set, nulls included): the
    bytes that are pinned, digested and sent to workers."""
    value = overrides.model_dump(mode="json", exclude_unset=True)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def parse_overrides(data: bytes) -> Variant:
    """The overlay `overrides_bytes` wrote; ValueError (pydantic's included) when it is not a valid overlay."""
    return Variant.model_validate_json(data)
