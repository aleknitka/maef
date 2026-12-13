"""Inline overlays on runs (`RunRequest.overrides`): pinned, digested, stored with the run, re-derived by the worker."""

import pytest

from conftest import FakeAdapter
from maef_api.channel import LocalChannel
from maef_api.client import MaefClient
from maef_api.definitions import compute_definition_digest
from maef_api.ledger import Ledger
from maef_api.manifest import build_conditions, digest_conditions
from maef_api.models import AgentDefinition, RunRequest, Variant
from maef_api.render import render_agent
from maef_api.runs import Runs
from maef_api.variants import apply_overrides, overrides_bytes, parse_overrides
from maef_api.worker import Worker
from test_variants import BASE, api, definitions, env, post  # noqa: F401  # fixtures and helpers

OVERLAY = Variant.model_validate({"skills": {"remove": ["skills/b.md"]}, "budget": {"max_tokens": 40000}})


def test_the_digest_of_a_definition_without_an_overlay_is_unchanged():
    # Pinned: this literal was computed before overlays existed. A change here breaks every stored digest.
    assert (
        compute_definition_digest(b"agent: x\n", {"SYSTEM.md": b"hi"}, {"m": b"mcp"}, "v")
        == compute_definition_digest(b"agent: x\n", {"SYSTEM.md": b"hi"}, {"m": b"mcp"}, "v", b"")
        == "1bb0822aaba9783d87027ffca9a5f51aedd24d53d1dbf5bd5580c88a906e50c2"
    )


def test_an_overlay_is_digested_and_canonical():
    base = compute_definition_digest(b"a", {"SYSTEM.md": b"s"})
    one = compute_definition_digest(b"a", {"SYSTEM.md": b"s"}, None, None, b'{"x":1}')
    two = compute_definition_digest(b"a", {"SYSTEM.md": b"s"}, None, None, b'{"x":2}')
    assert len({base, one, two}) == 3
    # key order and explicit nulls: the bytes are canonical for what the author set
    a = Variant.model_validate({"budget": {"max_tokens": 5}, "instructions": "ALT.md"})
    b = Variant.model_validate({"instructions": "ALT.md", "budget": {"max_tokens": 5}})
    assert overrides_bytes(a) == overrides_bytes(b) == b'{"budget":{"max_tokens":5},"instructions":"ALT.md"}'
    assert parse_overrides(overrides_bytes(OVERLAY)) == OVERLAY
    assert overrides_bytes(parse_overrides(overrides_bytes(OVERLAY))) == overrides_bytes(OVERLAY)


def test_resolve_applies_the_overlay_after_the_named_variant(env):  # noqa: F811
    defs = definitions(env)
    plain = defs.resolve("demo@alt-prompt")
    pinned = defs.resolve("demo@alt-prompt", overrides=OVERLAY)
    assert pinned.variant == "alt-prompt" and pinned.overrides_bytes == overrides_bytes(OVERLAY)
    assert pinned.agent.instructions == "ALT.md" and pinned.agent.skills == ["skills/a.md"]
    assert pinned.agent.budget.max_tokens == 40000
    assert pinned.agent == apply_overrides(plain.agent, OVERLAY)
    assert set(pinned.files) == {"ALT.md", "skills/a.md"}
    assert pinned.definition_digest != plain.definition_digest
    assert defs.resolve("demo").overrides_bytes == b"" and defs.resolve("demo").definition_digest == (
        compute_definition_digest(defs.resolve("demo").definition_bytes, defs.resolve("demo").files)
    )


def test_an_overlay_cannot_widen_the_agent(env):  # noqa: F811
    from maef_api.definitions import VariantRefused

    with pytest.raises(VariantRefused) as err:
        definitions(env).resolve("demo", overrides=Variant.model_validate({"tools": {"add": ["bash"]}}))
    assert err.value.code == "variant_widens"


def submit(env, ref="demo@cheap", overrides=OVERLAY):  # noqa: F811
    ledger = Ledger(env.tmp / "w.db")
    ledger.ensure_account("default", 5_000_000)
    runs = Runs(definitions(env), ledger, execution_enabled=lambda: True, allow_dirty=lambda: True)
    return ledger, runs.submit(RunRequest(agent_id=ref, instruction="Hi", overrides=overrides)).id


def test_the_overlay_is_stored_with_the_run_and_the_worker_verifies_it(env):  # noqa: F811
    ledger, run_id = submit(env)
    adapter = FakeAdapter()
    assert Worker(LocalChannel(ledger), lambda profile: adapter, worker_id="w1").run_once() is True
    detail = ledger.get(run_id)
    assert detail.status == "succeeded", detail.terminal_reason
    assert detail.variant == "cheap"
    # the effective agent the model saw: cheap's budget is narrowed again by the overlay, skills lose b.md
    assert len(adapter.calls) == 1


class Tampering(LocalChannel):
    def __init__(self, ledger, **update):
        super().__init__(ledger)
        self.update = update

    def claim(self, worker_id):
        lease = super().claim(worker_id)
        pinned = lease.task.pinned
        update = {k: (v(pinned) if callable(v) else v) for k, v in self.update.items()}
        return lease.model_copy(
            update={"task": lease.task.model_copy(update={"pinned": pinned.model_copy(update=update)})}
        )


@pytest.mark.parametrize(
    "update",
    [
        {"overrides_bytes": b'{"budget":{"max_tokens":99999}}'},  # the digest no longer matches
        {"overrides_bytes": b""},  # the overlay dropped
        {  # digest recomputed over a different overlay: the agent no longer follows from the bytes
            "overrides_bytes": b'{"instructions":"ALT.md"}',
            "definition_digest": lambda p: compute_definition_digest(
                p.definition_bytes, p.files, p.mcp_bytes, p.variant, b'{"instructions":"ALT.md"}'
            ),
        },
    ],
)
def test_a_tampered_overlay_is_a_definition_mismatch(env, update):  # noqa: F811
    ledger, run_id = submit(env)
    calls = []
    worker = Worker(Tampering(ledger, **update), lambda profile: calls.append(profile), worker_id="w1")
    assert worker.run_once() is True
    detail = ledger.get(run_id)
    assert (detail.status, detail.terminal_reason) == ("failed", "definition_mismatch")
    assert calls == []


def test_the_manifest_records_the_overlay_only_when_there_is_one(env):  # noqa: F811
    defs = definitions(env)
    plain, over = defs.resolve("demo"), defs.resolve("demo", overrides=OVERLAY)
    c_plain = build_conditions(plain, plain.agent.budget, "t", [], harness=("1", None, None))
    c_over = build_conditions(over, over.agent.budget, "t", [], harness=("1", None, None))
    assert "overrides.json" not in c_plain.agent.files
    assert set(c_plain.agent.model_dump()) == set(AgentDefinition.model_fields) & set(c_plain.agent.model_dump()) | {
        "definition_digest",
        "variant",
        "files",
        "git_rev",
        "dirty",
        "budget",
    }
    assert c_over.agent.files["overrides.json"]
    assert digest_conditions(c_over)[0] != digest_conditions(c_plain)[0]
    again = defs.resolve("demo")
    assert (
        digest_conditions(build_conditions(again, again.agent.budget, "t", [], harness=("1", None, None)))[0]
        == (digest_conditions(c_plain)[0])
    )


def leaves(value, path=""):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from leaves(v, f"{path}/{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from leaves(v, f"{path}/{i}")
    else:
        yield path, value


def test_a_request_differs_from_the_base_only_in_the_overlaid_factor(env):  # noqa: F811
    defs = definitions(env)
    base = render_agent(defs, "demo").request
    # a sampling setting: exactly that setting moves
    temp = render_agent(defs, "demo", overrides=Variant.model_validate({"runtime": {"model": {"temperature": 0.25}}}))
    changed = {p for p, v in leaves(temp.request) if dict(leaves(base)).get(p) != v}
    assert changed and all("temperature" in p.lower() for p in changed), changed
    # the instructions: the overlay renders what the same named variant renders
    alt = render_agent(defs, "demo", overrides=Variant.model_validate({"instructions": "ALT.md"})).request
    assert alt == render_agent(defs, "demo@alt-prompt").request != base
    # a budget-only overlay changes no request
    assert (
        render_agent(defs, "demo", overrides=Variant.model_validate({"budget": {"max_tokens": 5000}})).request == base
    )


def test_over_http_a_run_carries_its_overlay(api):  # noqa: F811
    client = MaefClient(api.transport)
    run_id = client.submit("demo", "Hello", overrides={"skills": {"remove": ["skills/b.md"]}})["run_id"]
    other = client.submit("demo", "Hello")["run_id"]
    assert api.finish_queued() and api.finish_queued()
    first, second = client.get_run(run_id), client.get_run(other)
    assert (first["status"], second["status"]) == ("succeeded", "succeeded")
    assert first["definition_digest"] != second["definition_digest"]
    preview = client.preview("demo", "Hello", overrides={"skills": []})
    assert preview["skills"] == []


def test_over_http_a_widening_or_unknown_overlay_is_refused(api):  # noqa: F811
    status, body = post(api, "/api/v1/runs", agent_id="demo", instruction="Hi", overrides={"tools": {"add": ["bash"]}})
    assert status == 409 and body["detail"]["code"] == "variant_widens"
    status, _ = post(api, "/api/v1/runs", agent_id="demo", instruction="Hi", overrides={"nonsense": 1})
    assert status == 422
    assert api.ledger.list() == []


def test_agent_render_accepts_an_overlay_file(tmp_path, monkeypatch, capsys):
    import yaml

    from maef_api.cli import EXIT_FAILURE, EXIT_OK
    from maef_api.cli import main as cli_main
    from test_experiment_spec import make_project

    monkeypatch.setenv("MAEF_HOME", str(make_project(tmp_path)))
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(yaml.safe_dump({"runtime": {"skills_mode": "inline"}}))
    assert cli_main(["agent", "render", "tdd-engineer", "--format", "json"]) == EXIT_OK
    base = capsys.readouterr().out
    assert cli_main(["agent", "render", "tdd-engineer", "--format", "json", "--overrides", str(overlay)]) == EXIT_OK
    inline = capsys.readouterr().out
    assert inline != base and "<skill path=" in inline
    overlay.write_text(yaml.safe_dump({"nonsense": 1}))
    assert cli_main(["agent", "render", "tdd-engineer", "--overrides", str(overlay)]) == EXIT_FAILURE
    assert "--overrides" in capsys.readouterr().err
