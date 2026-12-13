"""skills_mode (inline | on_demand) and per-agent tool_limits (runtime.*): rendering, variants, limits, manifest."""

import hashlib
import json

import pytest
import yaml

from maef_api.definitions import Definitions, PinnedDefinition, ResolveError
from maef_api.lint import lint_repo
from maef_api.manifest import build_conditions, digest_conditions
from maef_api.models import AgentDefinition
from maef_api.registry import AgentRegistry, ModelProfileRegistry
from maef_api.sandbox import ExecResult, FakeSandbox
from maef_api.tools import DEFAULT_EXEC_TIMEOUT, MAX_RESULT_BYTES, BuiltinTools
from maef_api.variants import apply_variant
from test_api import PROFILE
from test_manifest import conditions, digest, inputs
from test_tools import SANDBOX_FOR_TOOLS

# Pinned before skills_mode existed: the sha256 of the system prompt for the fixture below, and the manifest
# digest test_manifest.inputs() produced at the commit before this change.
ON_DEMAND_SYSTEM = "You are careful.\n\nCite sources.\n"
ON_DEMAND_SYSTEM_SHA256 = hashlib.sha256(ON_DEMAND_SYSTEM.encode()).hexdigest()
STORED_MANIFEST_DIGEST = "739e09320e9fae4555d45dfe22c8e86d6b67b373090fb7a2b7bbb219ae2689ad"

SKILLS = {"skills/b/SKILL.md": b"skill b\n", "skills/a/SKILL.md": b"skill a\n"}


def agent_def(**runtime) -> AgentDefinition:
    return AgentDefinition.model_validate(
        {
            "schema_version": "maef.dev/v1alpha1",
            "id": "demo",
            "version": "0.1.0",
            "display_name": "D",
            "description": "d",
            "skills": list(SKILLS),
            "tools": ["current_time", "read_agent_file"],
            "runtime": runtime,
            "variants": {
                "inline": {"runtime": {"skills_mode": "inline"}},
                "tight": {"runtime": {"tool_limits": {"exec_timeout_s": 5, "max_result_bytes": 2048}}},
                "wide": {"runtime": {"tool_limits": {"exec_timeout_s": 500}}},
            },
        }
    )


def pinned(agent: AgentDefinition, system: str = ON_DEMAND_SYSTEM) -> PinnedDefinition:
    from test_manifest import _profile

    return PinnedDefinition(
        agent=agent,
        profile=_profile(),
        instructions=system,
        files={"SYSTEM.md": system.encode(), **SKILLS},
        definition_bytes=b"x",
        git_rev=None,
        dirty=False,
        definition_digest="d" * 64,
        profile_digest="p" * 64,
    )


def test_skills_mode_on_demand_prompt_is_byte_identical():
    prompt = pinned(agent_def()).system_prompt()
    assert prompt == ON_DEMAND_SYSTEM
    assert hashlib.sha256(prompt.encode()).hexdigest() == ON_DEMAND_SYSTEM_SHA256
    assert pinned(agent_def(skills_mode="on_demand")).system_prompt() == ON_DEMAND_SYSTEM


def test_skills_mode_inline_orders_by_path_with_delimiters_and_keeps_read_agent_file():
    a = agent_def(skills_mode="inline")
    prompt = pinned(a).system_prompt()
    assert prompt == (
        ON_DEMAND_SYSTEM
        + '\n\n<skill path="skills/a/SKILL.md">\nskill a\n\n</skill>'
        + '\n\n<skill path="skills/b/SKILL.md">\nskill b\n\n</skill>'
    )
    assert "read_agent_file" in a.tools
    tools = BuiltinTools(a.tools, SKILLS)
    assert [s.name for s in tools.specs()] == ["current_time", "read_agent_file"]
    assert tools.invoke("read_agent_file", {"path": "skills/a/SKILL.md"}).content == "skill a\n"


def test_skills_mode_inline_without_skills_is_the_plain_prompt():
    a = agent_def(skills_mode="inline").model_copy(update={"skills": []})
    assert pinned(a).system_prompt() == ON_DEMAND_SYSTEM


def test_skills_mode_variant_overrides_the_base():
    assert apply_variant(agent_def(), "inline").runtime.skills_mode == "inline"
    assert apply_variant(agent_def(skills_mode="inline"), "tight").runtime.skills_mode == "inline"
    assert apply_variant(agent_def(), "tight").runtime.skills_mode == "on_demand"


def test_tool_limits_variant_merges_field_by_field():
    base = agent_def(tool_limits={"exec_timeout_s": 10, "max_result_bytes": 4096})
    limits = apply_variant(base, "tight").runtime.tool_limits
    assert (limits.exec_timeout_s, limits.max_result_bytes) == (5, 2048)
    assert apply_variant(base, "inline").runtime.tool_limits.exec_timeout_s == 10
    kept = apply_variant(agent_def(tool_limits={"max_result_bytes": 4096}), "wide").runtime.tool_limits
    assert (kept.exec_timeout_s, kept.max_result_bytes) == (500, 4096)


def _tools(limits, result, deadline=lambda: 1000.0):
    seen = {}

    def run(argv, stdin):
        return result

    session = FakeSandbox(run).provision(SANDBOX_FOR_TOOLS, "r1")
    real = session.exec

    def exec_(argv, **kw):
        seen.update(kw)
        return real(argv, **kw)

    session.exec = exec_
    tools = BuiltinTools(["run_command"], {}, session=session, exec_timeout=deadline, limits=limits)
    return tools, seen


def test_tool_limits_exec_timeout_applies_and_the_deadline_still_caps():
    limits = AgentDefinition.model_validate(
        {**agent_def().model_dump(), "runtime": {"tool_limits": {"exec_timeout_s": 5}}}
    )
    limits = limits.runtime.tool_limits
    tools, seen = _tools(limits, ExecResult(0, b"", b""))
    tools.invoke("run_command", {"argv": ["ls"]})
    assert seen["timeout"] == 5
    tools, seen = _tools(limits, ExecResult(0, b"", b""), deadline=lambda: 2.0)
    tools.invoke("run_command", {"argv": ["ls"]})
    assert seen["timeout"] == 2.0
    tools, seen = _tools(None, ExecResult(0, b"", b""))
    tools.invoke("run_command", {"argv": ["ls"]})
    assert seen["timeout"] == DEFAULT_EXEC_TIMEOUT


def test_tool_limits_max_result_bytes_truncates_run_command_and_other_tools():
    limits = agent_def(tool_limits={"max_result_bytes": 2048}).runtime.tool_limits
    tools, _ = _tools(limits, ExecResult(0, b"x" * 100_000, b"y" * 100_000))
    result = tools.invoke("run_command", {"argv": ["ls"]})
    body = json.loads(result.content)  # still valid JSON after narrowing
    assert body["truncated"] is True and len(result.content.encode()) <= 2048
    reader = BuiltinTools(["read_agent_file"], {"big.md": b"a" * 5000}, limits=limits)
    out = reader.invoke("read_agent_file", {"path": "big.md"}).content
    assert out.endswith("\n[truncated]") and len(out.encode()) <= 2048 + len("\n[truncated]")
    default = BuiltinTools(["read_agent_file"], {"big.md": b"a" * 5000}).invoke("read_agent_file", {"path": "big.md"})
    assert default.content == "a" * 5000 and MAX_RESULT_BYTES > 5000


def test_tool_limits_above_the_global_limit_are_refused_by_the_model_check_resolve_and_lint(tmp_path):
    from maef_api.tools import tool_limit_problems

    limits = agent_def(tool_limits={"exec_timeout_s": 120, "max_result_bytes": 1_000_000}).runtime.tool_limits
    assert tool_limit_problems(limits) == [
        "tool_limits.exec_timeout_s 120 exceeds the global limit 30; limits can only narrow",
        f"tool_limits.max_result_bytes 1000000 exceeds the global limit {MAX_RESULT_BYTES}; limits can only narrow",
    ]
    body = {
        "schema_version": "maef.dev/v1alpha1",
        "id": "demo",
        "version": "0.1.0",
        "display_name": "D",
        "description": "d",
        "runtime": {"model_profile": "p-one", "tool_limits": {"exec_timeout_s": 120}},
        "variants": {"slow": {"runtime": {"tool_limits": {"exec_timeout_s": 90}}}},
    }
    (tmp_path / "model-profiles").mkdir()
    (tmp_path / "model-profiles" / "p-one.yaml").write_text(PROFILE.format(id="p-one", extra=""))
    d = tmp_path / "agents" / "demo"
    d.mkdir(parents=True)
    (d / "SYSTEM.md").write_text("hi")
    (d / "agent.yaml").write_text(yaml.safe_dump(body))
    msgs = [f.message for f in lint_repo(tmp_path) if f.severity == "error"]
    assert any("tool_limits.exec_timeout_s 120 exceeds the global limit 30; limits can only narrow" in m for m in msgs)
    assert any(m.startswith("variants.slow: ") and "exec_timeout_s 90 exceeds" in m for m in msgs)
    resolver = Definitions(AgentRegistry(tmp_path / "agents"), ModelProfileRegistry(tmp_path / "model-profiles"))
    with pytest.raises(ResolveError, match="exceeds the global limit 30; limits can only narrow"):
        resolver.resolve("demo")
    with pytest.raises(ResolveError, match="exceeds the global limit 30"):
        resolver.resolve("demo@slow")


def test_skills_mode_inline_renders_into_the_pinned_prompt_and_lint_flags_binary_skills(tmp_path):
    (tmp_path / "model-profiles").mkdir()
    (tmp_path / "model-profiles" / "p-one.yaml").write_text(PROFILE.format(id="p-one", extra=""))
    d = tmp_path / "agents" / "demo"
    (d / "skills").mkdir(parents=True)
    (d / "SYSTEM.md").write_text("hi")
    (d / "skills" / "z.md").write_text("zed")
    (d / "skills" / "a.md").write_text("ay")
    body = {
        "schema_version": "maef.dev/v1alpha1",
        "id": "demo",
        "version": "0.1.0",
        "display_name": "D",
        "description": "d",
        "skills": ["skills/z.md", "skills/a.md"],
        "runtime": {"model_profile": "p-one", "skills_mode": "inline"},
    }
    (d / "agent.yaml").write_text(yaml.safe_dump(body))
    resolver = Definitions(AgentRegistry(tmp_path / "agents"), ModelProfileRegistry(tmp_path / "model-profiles"))
    p = resolver.resolve("demo")
    assert p.instructions == "hi"
    assert (
        p.system_prompt()
        == 'hi\n\n<skill path="skills/a.md">\nay\n</skill>\n\n<skill path="skills/z.md">\nzed\n</skill>'
    )
    assert [f for f in lint_repo(tmp_path) if f.severity == "error"] == []
    (d / "skills" / "a.md").write_bytes(b"\xff\xfe")
    assert any("inline needs UTF-8" in f.message for f in lint_repo(tmp_path))
    with pytest.raises(ResolveError, match="not"):
        resolver.resolve("demo")


def _digest_for(agent: AgentDefinition) -> str:
    kw = inputs()
    base = kw["pinned"].agent
    merged = base.model_copy(update={"runtime": agent.runtime})
    pin = kw.pop("pinned").model_copy(update={"agent": merged})
    return digest_conditions(build_conditions(pin, kw.pop("budget"), kw.pop("instruction"), kw.pop("tools"), **kw))[0]


def test_skills_mode_manifest_digest_is_unchanged_at_defaults():
    assert digest() == STORED_MANIFEST_DIGEST
    h = conditions().harness
    assert (h.skills_mode, h.exec_timeout_seconds, h.max_tool_result_bytes) == (
        "on_demand",
        DEFAULT_EXEC_TIMEOUT,
        MAX_RESULT_BYTES,
    )


def test_tool_limits_and_skills_mode_change_the_manifest_digest_when_not_default():
    base = agent_def()
    default = _digest_for(base)
    assert default == STORED_MANIFEST_DIGEST
    inline = _digest_for(agent_def(skills_mode="inline"))
    timeout = _digest_for(agent_def(tool_limits={"exec_timeout_s": 5}))
    size = _digest_for(agent_def(tool_limits={"max_result_bytes": 2048}))
    assert len({default, inline, timeout, size}) == 4
    # A limit equal to the global one is the default: nothing to record.
    assert _digest_for(agent_def(tool_limits={"exec_timeout_s": DEFAULT_EXEC_TIMEOUT})) == default
