"""The commands in README.md and docs/QUICKSTART.md (U.3, maef#521): every line of every bash block is either run
here or listed in UNCHECKED with the reason it needs a live server, a model, the network or the full toolchain - so
a new command block can never go unchecked by accident. The YAML experiment in the docs is written out, validated,
and must match the shipped example.
"""

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
MAEF = shutil.which("maef")
BLOCK = re.compile(r"```(bash|yaml)\n(.*?)```", re.S)
# The commands this test runs: local, no network, no server, quick.
RUNNABLE = re.compile(r"^uv run maef (demo\b|init\b|experiment (validate|plan)\b)")
# Lines that are not run here, and why. Prefix match.
UNCHECKED = {
    "uv sync": "installs the environment; the test runs inside it",
    "ollama pull": "downloads a model",
    "export ": "sets a secret for the live server",
    "make api": "starts the API server",
    "MAEF_EXECUTION_ENABLED=1": "starts the API server (with the execution flags)",
    "make worker": "starts the worker",
    "make tui": "starts the TUI (needs Bun)",
    "make check": "runs this suite",
    "make test": "runs a test suite",
    "uv run pytest": "runs this suite",
    "cd apps/tui": "needs Bun",
    "maef run ": "needs the API, a worker and a model",
    "uv run maef api": "starts the API server",
    "uv run maef worker": "starts the worker",
    "uv run maef experiment run": "needs the API, a worker and a model",
    "uv run maef experiment status": "needs the API and the experiment id",
    "uv run maef experiment report": "needs the API and the experiment id",
    "uv run maef admin": "creates credentials in the ledger",
    "uv tool install": "installs the release wheel (network)",
    "mkdir my-agents": "changes directory for the release install",
    "maef init": "the release install path; the QUICKSTART `init` is run",
    "maef lint": "a fresh project's lint reports example profiles it does not ship (U.5)",
    "uv run maef lint": "same as `maef lint`",
}


def classify(line: str) -> str:
    """'run', or the reason the line is not run; fails on a line nobody accounted for."""
    if RUNNABLE.match(line):
        return "run"
    for prefix, reason in UNCHECKED.items():
        if line.startswith(prefix):
            return reason
    raise AssertionError(f"unaccounted documented command: {line!r}: run it, or add it to UNCHECKED with a reason")


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / "maef.toml").write_text("")
    shutil.copytree(ROOT / "agents", project / "agents")
    for name in ("sandbox-profiles", "mcp-servers"):
        if (ROOT / name).is_dir():
            shutil.copytree(ROOT / name, project / name)
    return project


def _env(project: Path) -> dict[str, str]:
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("MAEF_")},
        "MAEF_HOME": str(project),
        "NO_COLOR": "1",
    }


def test_every_documented_command_is_run_or_listed(tmp_path):
    if MAEF is None:
        pytest.skip("the maef console script is not on PATH")
    project = _project(tmp_path)
    env = _env(project)
    ran: set[str] = set()
    for doc in (ROOT / "README.md", ROOT / "docs" / "QUICKSTART.md"):
        for kind, block in BLOCK.findall(doc.read_text(encoding="utf-8")):
            if kind == "yaml":
                spec = yaml.safe_load(block)
                if isinstance(spec, dict) and str(spec.get("schema_version", "")).startswith("maef.dev"):
                    (project / f"{spec['id']}.yaml").write_text(block)
                    shipped = yaml.safe_load((ROOT / "experiments" / "examples" / f"{spec['id']}.yaml").read_text())
                    assert spec == shipped, f"{doc.name} and experiments/examples/{spec['id']}.yaml have drifted"
                continue
            for raw in block.splitlines():
                line = re.sub(r"\s+#.*$", "", raw).strip()
                if not line or classify(line) != "run" or line in ran:
                    continue
                argv = shlex.split(line)[3:]  # drop `uv run maef`
                done = subprocess.run(
                    [MAEF, *argv],
                    cwd=project,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
                assert done.returncode == 0, f"{line}\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}"
                ran.add(line)
    assert {
        "uv run maef demo",
        "uv run maef init --backend ollama",
        "uv run maef experiment validate hello-ab.yaml",
        "uv run maef experiment plan hello-ab.yaml",
    } <= ran
