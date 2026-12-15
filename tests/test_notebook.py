"""The first-experiment notebook runs top to bottom (U.6). No Jupyter needed: the code cells are read from the
notebook's JSON and executed in order in one fresh interpreter, which is what a reader's kernel does. About 25 s
(it runs `maef demo`), so it is part of `make check`. The notebook asserts that its recomputed effect equals the
report's, so this also covers `paired_effect` on the demo experiment."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("pandas")

NOTEBOOK = Path(__file__).resolve().parent.parent / "examples" / "notebooks" / "first-experiment.ipynb"
RUNNER = """
import json, sys
g = {}
for c in json.load(open(sys.argv[1]))["cells"]:
    if c["cell_type"] == "code":
        exec(compile("".join(c["source"]), "cell", "exec"), g)
"""


def test_notebook_is_valid_json_with_code_and_prose():
    nb = json.loads(NOTEBOOK.read_text())
    kinds = [c["cell_type"] for c in nb["cells"]]
    assert nb["nbformat"] == 4 and "code" in kinds and "markdown" in kinds
    assert all(c["outputs"] == [] and c["execution_count"] is None for c in nb["cells"] if c["cell_type"] == "code")


def test_notebook_runs_and_its_effect_matches_the_report(tmp_path):
    env = {**os.environ, "MPLBACKEND": "Agg", "TMPDIR": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, "-I", "-c", RUNNER, str(NOTEBOOK)], capture_output=True, text=True, env=env, timeout=300
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "recomputed" in done.stdout and "report" in done.stdout
