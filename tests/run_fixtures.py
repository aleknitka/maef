"""Recorded runs under tests/fixtures/runs/<name>/ and a loader that turns one into `RunData`.

A fixture directory holds `run.json` (a RunRecord), `events.jsonl` (the run's events: seq, type, ts, payload),
and optionally `transcript.jsonl` and `grades.json` ({grader: result}). They were produced by running the real
harness with a scripted fake model and a fake sandbox, then adding an `egress.summary` event to `non_tdd` by hand.
"""

import json
from pathlib import Path

from maef_api.models import RunRecord
from maef_api.scoring import RunData

FIXTURES = Path(__file__).parent / "fixtures" / "runs"
NAMES = ("tdd_success", "non_tdd", "budget_ended", "infra_loss", "no_transcript")


def load_run(name: str, price=None) -> RunData:
    """`RunData` of the fixture `name`; the transcript is read lazily, like the real loader, and is absent when
    the directory has no `transcript.jsonl`."""
    root = FIXTURES / name
    record = RunRecord.model_validate(json.loads((root / "run.json").read_text()))
    events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines() if line]
    grades_file = root / "grades.json"
    grades = json.loads(grades_file.read_text()) if grades_file.exists() else {}
    transcript = root / "transcript.jsonl"
    loader = (lambda: transcript.read_text()) if transcript.exists() else None
    return RunData(record, events, grades, price, loader)
