"""Bench replay: the transcript view, the event-only view, truncation and the JSON shape."""

import json
from pathlib import Path

import pytest

from maef_api.bench import replay
from maef_api.cli import main

FIXTURES = Path(__file__).parent / "fixtures" / "runs"
AWS_RUNS = Path(__file__).parents[1] / "docs" / "bench-runs" / "2026-11-24-inkling-2-mini" / "aws"


def _build(name: str) -> dict:
    return replay.build(replay.load(str(FIXTURES / name)))


def test_transcript_view_shows_turns_arguments_and_running_totals():
    data = _build("tdd_success")
    assert data["transcript"] is True
    assert [t["turn"] for t in data["turns"]] == [1, 2, 3, 4, 5]
    first = data["turns"][0]
    assert first["tool_calls"][0]["arguments"]["argv"] == ["sh", "-c", "cat > /workspace/test_add.py"]
    assert first["tool_results"][0]["exit_code"] == 0  # the transcript's result, not the event's size only
    assert first["running"] == {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001}
    assert data["turns"][-1]["running"]["input_tokens"] == 1000
    text = replay.render(data)
    assert "reply: Done: add() implemented." in text
    assert "turn 1" in text and "running: in 1000, out 110" in text


def test_event_only_view_without_a_transcript():
    data = _build("no_transcript")
    assert data["transcript"] is False
    assert data["turns"][0]["tool_calls"] == []  # no tools in this fixture; the events still give usage
    assert data["turns"][0]["usage"]["input_tokens"] == 120
    text = replay.render(data)
    assert text.splitlines()[1] == "transcript: off for this run, showing events only"


def test_json_shape_is_stable():
    data = _build("tdd_success")
    assert set(data) == {"run_id", "agent_id", "status", "terminal_reason", "transcript", "turns", "totals"}
    assert set(data["turns"][0]) == {
        "turn",
        "request",
        "response",
        "usage",
        "tool_calls",
        "tool_results",
        "running",
        "reply",
    }
    assert set(data["totals"]) == {"input_tokens", "output_tokens", "cost_usd", "turns"}
    json.dumps(data)  # serialisable as is


def test_long_text_is_truncated_unless_full():
    source = {
        "run_id": "x",
        "run": {},
        "events": [],
        "transcript": [
            {"type": "assistant", "turn": 1, "text": "a" * 1000, "reasoning": "r" * 1000, "tool_calls": [], "usage": {}}
        ],
    }
    data = replay.build(source)
    short = replay.render(data)
    assert "--full to expand" in short and "a" * 1000 not in short
    assert "a" * 1000 in replay.render(data, full=True)


@pytest.mark.parametrize("run_dir", sorted(p for p in AWS_RUNS.iterdir() if (p / "events.jsonl").exists()))
def test_recorded_aws_runs_replay_from_raw_data(run_dir):
    data = replay.build(replay.load(str(run_dir)))
    assert data["transcript"] is False
    assert data["turns"], "events were read"
    assert replay.render(data)


def test_cli_replays_a_directory(capsys):
    assert main(["bench", "replay", str(FIXTURES / "tdd_success")]) == 0
    out = capsys.readouterr().out
    assert "transcript: recorded" in out
    assert main(["bench", "replay", str(FIXTURES / "tdd_success"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == "tdd_success"
