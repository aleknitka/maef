"""`maef agent render` (2.7): the first request a run would send, built by the adapters' own build_request."""

import json
import threading

import pytest
import yaml

from fake_model import make_server
from maef_api import cli
from maef_api.adapters.anthropic import AnthropicAdapter
from maef_api.adapters.base import Message, ToolSpec
from maef_api.adapters.bedrock import BedrockAdapter
from maef_api.adapters.openai_compatible import OpenAICompatibleAdapter
from maef_api.credentials import Credentials
from maef_api.definitions import Definitions
from maef_api.experiments import project_definitions
from maef_api.harness import LedgerSink, PreparedRun, execute
from maef_api.ledger import Ledger
from maef_api.manifest import canonical_json
from maef_api.models import Budget, ModelEndpointProfile, ModelSettings
from maef_api.tools import BuiltinTools
from test_http_adapters import make_profile

TASK = "Summarise the quarter."
KEY_VAR = "MAEF_RENDER_TEST_KEY"


def profile_yaml(pid, kind, base_url="http://127.0.0.1:9/v1", cred="none:local"):
    endpoint = {
        "openai-compatible": f'{{kind: openai-compatible, base_url: "{base_url}", model_id: m-1}}',
        "anthropic": '{kind: anthropic, base_url: "https://api.anthropic.com", model_id: claude-x}',
        "bedrock-converse": "{kind: amazon-bedrock, region: eu-north-1, model_id: bedrock.m, routing: global}",
    }[kind]
    dialect = {"bedrock-converse": "bedrock-converse"}.get(kind, kind)
    cred = "aws:default-chain" if kind == "bedrock-converse" else cred
    return (
        f"schema_version: maef.dev/v1alpha1\nid: {pid}\nversion: 0.1.0\ndisplay_name: T\nvendor: T\n"
        f"api_dialect: {dialect}\nendpoint: {endpoint}\ncredential_ref: {cred}\nmax_retries: 0\n"
    )


def make_project(root, base_url="http://127.0.0.1:9/v1", mcp=False):
    (root / "model-profiles").mkdir(parents=True)
    (root / "model-profiles" / "local.yaml").write_text(profile_yaml("local", "openai-compatible", base_url))
    (root / "model-profiles" / "claude.yaml").write_text(profile_yaml("claude", "anthropic", cred=f"env:{KEY_VAR}"))
    (root / "model-profiles" / "bedrock.yaml").write_text(profile_yaml("bedrock", "bedrock-converse"))
    d = root / "agents" / "demo"
    (d / "skills").mkdir(parents=True)
    (d / "SYSTEM.md").write_text("You are careful.\n")
    (d / "skills" / "a.md").write_text("skill a\n")
    body = {
        "schema_version": "maef.dev/v1alpha1",
        "id": "demo",
        "version": "0.1.0",
        "display_name": "D",
        "description": "d",
        "skills": ["skills/a.md"],
        "tools": ["current_time", "read_agent_file"],
        "runtime": {"model_profile": "local"},
        "variants": {
            "tuned": {
                "runtime": {
                    "skills_mode": "inline",
                    "model": {"temperature": 0.2, "top_p": 0.9, "seed": 7, "max_output_tokens": 256},
                    "tool_limits": {"exec_timeout_s": 5},
                }
            },
            "optional-seed": {
                "runtime": {"model": {"seed": 3, "temperature": 0.5, "optional": ["seed"]}},
            },
        },
    }
    (d / "agent.yaml").write_text(yaml.safe_dump(body))
    return root


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("MAEF_HOME", str(tmp_path))
    monkeypatch.delenv(KEY_VAR, raising=False)
    return make_project(tmp_path)


def render_cli(capsys, *argv):
    code = cli.main(["agent", "render", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_render_json_equals_the_first_request_the_fake_model_receives(tmp_path, monkeypatch):
    server = make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("MAEF_HOME", str(tmp_path))
        make_project(tmp_path, f"http://127.0.0.1:{server.server_address[1]}/v1")
        definitions = project_definitions(tmp_path)
        pinned = definitions.resolve("demo@tuned")
        store = Ledger(tmp_path / "l.db")
        store.ensure_account("default", 5_000_000)
        budget = Budget(max_tokens=200_000, max_turns=5)
        run_id = store.admit(pinned, budget, prompt_bytes=5000, instruction=TASK, allow_dirty=True)
        tools = BuiltinTools(pinned.agent.tools, pinned.files)
        run = PreparedRun(run_id, pinned, budget, store.get(run_id).reserved_tokens, TASK, tools)
        adapter = OpenAICompatibleAdapter(pinned.profile, Credentials({}))
        execute(LedgerSink(store, run_id), run, adapter)
        assert store.get(run_id).status == "succeeded"
        sent = server.requests[0]

        from maef_api.render import render_agent, render_json

        rendered = json.loads(render_json(render_agent(definitions, "demo@tuned", TASK)))
        assert rendered == sent
        assert canonical_json(rendered) == canonical_json(sent)
        assert sent["temperature"] == 0.2 and sent["seed"] == 7 and sent["max_tokens"] == 256
        assert '<skill path="skills/a.md">' in sent["messages"][0]["content"]  # skills_mode inline
        assert sent["messages"][1] == {"role": "user", "content": TASK}
        assert [t["function"]["name"] for t in sent["tools"]] == ["current_time", "read_agent_file"]
    finally:
        server.shutdown()
        server.server_close()


def test_render_cli_json_prints_only_the_body(project, capsys):
    code, out, err = render_cli(capsys, "demo@tuned", "--task", TASK, "--format", "json")
    assert code == 0 and err == ""
    body = json.loads(out)
    assert body["messages"][-1]["content"] == TASK and body["temperature"] == 0.2
    assert "Authorization" not in out and "Bearer" not in out


def test_render_text_has_every_section_and_shows_ignored_settings(project, capsys):
    code, out, _ = render_cli(capsys, "demo@optional-seed", "--task", TASK, "--profile", "claude")
    assert code == 0
    for title in (
        "system prompt",
        "first user message",
        "tool definitions",
        "model settings",
        "tool limits",
        "model profile",
        "digests",
    ):
        assert f"== {title} ==" in out
    assert "You are careful." in out and TASK in out and '"name": "current_time"' in out
    assert "seed: ignored value=3" in out  # anthropic cannot send a seed; it is optional
    assert "temperature: sent value=0.5 wire=temperature" in out
    assert "max_output_tokens: sent" in out and "wire=max_tokens" in out
    assert "reasoning_effort: unset" in out
    assert "exec_timeout_seconds: 30" in out and "max_tool_result_bytes: 32768" in out
    assert "profile: claude" in out and "endpoint kind: anthropic" in out
    assert "definition digest: " in out and "manifest digest (would-be): " in out
    assert "assumes:" in out and "run time only:" in out


def test_render_default_task_is_a_placeholder(project, capsys):
    _, out, _ = render_cli(capsys, "demo")
    assert "task: <task instruction>" in out


def test_render_diff_between_variants_shows_differing_lines(project, capsys):
    code, out, _ = render_cli(capsys, "demo", "--task", TASK, "--diff", "demo@tuned")
    assert code == 0
    assert "--- demo" in out and "+++ demo@tuned" in out
    assert "+temperature: sent value=0.2 wire=temperature" in out
    assert '+<skill path="skills/a.md">' in out
    assert "+exec_timeout_seconds: 5" in out and "-exec_timeout_seconds: 30" in out
    code, out, _ = render_cli(capsys, "demo", "--task", TASK, "--diff", "demo", "--format", "json")
    assert code == 0 and out == ""
    code, out, _ = render_cli(capsys, "demo", "--task", TASK, "--diff", "demo@tuned", "--format", "json")
    assert '+  "temperature": 0.2' in out


def test_render_profile_override_changes_the_request_shape(project, capsys):
    _, base, _ = render_cli(capsys, "demo", "--format", "json")
    _, claude, _ = render_cli(capsys, "demo", "--profile", "claude", "--format", "json")
    _, bedrock, _ = render_cli(capsys, "demo", "--profile", "bedrock", "--format", "json")
    assert "messages" in json.loads(base) and json.loads(base)["model"] == "m-1"
    assert json.loads(claude)["model"] == "claude-x" and "system" in json.loads(claude)
    assert json.loads(bedrock)["modelId"] == "bedrock.m"


def test_render_unknown_agent_variant_and_profile_exit_1(project, capsys):
    for argv, text in (
        (["nope"], "Unknown agent: nope"),
        (["demo@missing"], "missing"),
        (["demo", "--profile", "ghost"], "Model profile not found: ghost"),
        (["demo@tuned", "--diff", "nope"], "Unknown agent: nope"),
    ):
        code, out, err = render_cli(capsys, *argv)
        assert (code, out) == (1, "") and text in err and err.startswith("error: ")


def test_render_refuses_a_profile_that_cannot_take_the_agents_settings(project, capsys):
    code, out, err = render_cli(capsys, "demo@tuned", "--profile", "claude")  # seed is not optional there
    assert code == 1 and out == "" and "seed is not supported by the anthropic adapter" in err


def test_render_needs_no_credentials(project, capsys, monkeypatch):
    monkeypatch.delenv(KEY_VAR, raising=False)
    code, out, err = render_cli(capsys, "demo", "--profile", "claude", "--format", "json")
    assert code == 0 and err == "" and json.loads(out)["model"] == "claude-x"


def test_render_notes_mcp_servers_it_does_not_start(project, capsys):
    from maef_api.definitions import PinnedDefinition  # noqa: F401
    from maef_api.models import McpServerManifest
    from maef_api.render import render_agent
    from test_manifest import _mcp

    original = Definitions._pin_mcp

    def pin(self, agent, src=None):
        m = _mcp()
        return [m], {m.id: b"id: fetch\n"}

    Definitions._pin_mcp = pin
    try:
        r = render_agent(project_definitions(project), "demo", TASK)
    finally:
        Definitions._pin_mcp = original
    assert isinstance(_mcp(), McpServerManifest)
    assert r.manifest_digest is None
    assert len(r.notes) == 1 and "fetch" in r.notes[0] and "not started" in r.notes[0]


# --- build_request, one test per adapter kind ---

TOOL = ToolSpec("t", "A tool.", {"type": "object", "properties": {}})
MSG = [Message("user", "hi")]
KW = {"system": "sys", "messages": MSG, "tools": [TOOL], "max_output_tokens": 50}


def test_render_build_request_openai_compatible():
    adapter = OpenAICompatibleAdapter(make_profile("openai-compatible", "http://127.0.0.1:9/v1"), Credentials({}))
    body = adapter.build_request(**KW, settings=ModelSettings(temperature=0.1))
    assert body == {
        "model": "m-1",
        "max_tokens": 50,
        "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        "temperature": 0.1,
        "tools": [
            {"type": "function", "function": {"name": "t", "description": "A tool.", "parameters": TOOL.input_schema}}
        ],
    }
    assert "tools" not in adapter.build_request(**{**KW, "tools": []})


def test_render_build_request_anthropic():
    profile = make_profile("anthropic", "https://api.anthropic.com", cred=f"env:{KEY_VAR}")
    adapter = AnthropicAdapter(profile, Credentials({}))  # no key anywhere: building needs none
    body = adapter.build_request(**KW, settings=ModelSettings(top_p=0.5, seed=1, optional=["seed"]))
    assert body == {
        "model": "m-1",
        "max_tokens": 50,
        "system": "sys",
        "messages": [{"role": "user", "content": "hi"}],
        "top_p": 0.5,
        "tools": [{"name": "t", "description": "A tool.", "input_schema": TOOL.input_schema}],
    }
    dropped = adapter.build_request(**KW, settings=ModelSettings(top_p=0.5), dropped=frozenset({"top_p"}))
    assert "top_p" not in dropped


def test_render_build_request_bedrock():
    profile = ModelEndpointProfile.model_validate(yaml.safe_load(profile_yaml("p-one", "bedrock-converse")))
    adapter = BedrockAdapter(profile)
    request = adapter.build_request(**KW, settings=ModelSettings(temperature=0.3, top_p=0.8))
    assert request["modelId"] == profile.endpoint.model_id
    assert request["system"] == [{"text": "sys"}]
    assert request["messages"] == [{"role": "user", "content": [{"text": "hi"}]}]
    assert request["inferenceConfig"] == {"maxTokens": 50, "temperature": 0.3, "topP": 0.8}
    assert request["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"] == {"json": TOOL.input_schema}
