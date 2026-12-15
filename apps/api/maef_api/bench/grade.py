"""Run a family's hidden-case grader against the collected deliverables in a locked-down, network-less container."""

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import yaml

from ..registry import sandbox_profiles_dir
from ..sandbox import detect_sandbox
from .code_graders import command_argv, command_result, stage_workspace
from .task_graders import image_problems

TIMEOUT_SECONDS = 120
NOT_DELIVERABLES = {"output.md", "transcript.jsonl", "run-manifest.json"}


def _error(msg: str) -> dict:
    return {"passed": 0, "failed": 0, "total": 0, "errors": [], "error": msg}


def _image() -> str:
    return yaml.safe_load((sandbox_profiles_dir() / "python-sandbox.yaml").read_text(encoding="utf-8"))["image"]


def _image_for(cases: list[dict]) -> str:
    """The suite's own grading image (`grader.image`, checked again here: digest-pinned unless the environment allows
    tags), else the python-sandbox profile image. Raises ValueError for a refused image."""
    custom = (cases[0].get("grader") or {}).get("image") if cases else None
    if custom is None:
        return _image()
    problems = image_problems(custom)
    if problems:
        raise ValueError(problems[0])
    return custom


def _mount_opts() -> str:
    # SELinux hosts need a relabel so the container may read the mounts; other hosts ignore the flag's absence.
    return "ro,Z" if Path("/sys/fs/selinux").exists() else "ro"


def command_timeout(cases: list[dict]) -> int:
    """The container's overall limit: `TIMEOUT_SECONDS`, or longer when the cases carry their own per-case limits."""
    limits = [float(c.get("timeout_s") or 0) for c in cases]
    if cases and cases[0].get("kind") == "command":
        return int(sum(limits)) + 15  # the command's own limit, plus the container's start-up
    return int(min(max(TIMEOUT_SECONDS, sum(limits) + 30), 3700))


def stage_deliverables(artifacts_dir: Path, dest: Path) -> list[str]:
    """Copy agent files (flattened by basename, skipping run metadata) into `dest`; return their names."""
    names = []
    for f in sorted(artifacts_dir.rglob("*")):
        if f.is_file() and f.name not in NOT_DELIVERABLES:
            shutil.copyfile(f, dest / f.name)
            os.chmod(dest / f.name, 0o644)
            names.append(f.name)
    return names


def run_grader(grader_source: str, cases: list[dict], artifacts_dir: Path) -> dict:
    """-> {"passed","failed","total","errors":[...]} or the same shape with an "error" string. Never raises."""
    try:
        sandbox = detect_sandbox()
        binary = shutil.which(sandbox.runtime) if sandbox else None
        if not sandbox or not binary:
            return _error("no podman or docker available")
        runtime, image = sandbox.runtime, _image_for(cases)
        with tempfile.TemporaryDirectory(prefix="maef-grade-") as tmp:
            work, grader = Path(tmp) / "work", Path(tmp) / "grader"
            for d in (Path(tmp), work, grader):
                d.mkdir(exist_ok=True)
                os.chmod(d, 0o755)  # noqa: S103  work/grader dirs must be traversable by the grader container's non-root user; no secrets inside
            command = bool(cases) and cases[0].get("kind") == "command"
            if command:
                stage_workspace(artifacts_dir, work)
            else:
                stage_deliverables(artifacts_dir, work)
            answer = artifacts_dir / "output.md"
            if answer.is_file() and not answer.is_symlink():  # the agent's reply, for graders that read it
                shutil.copyfile(answer, grader / "output.md")
            (grader / "grade.py").write_text(grader_source, encoding="utf-8")
            (grader / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
            for f in grader.iterdir():
                os.chmod(f, 0o644)
            name = f"maef-grade-{uuid.uuid4().hex[:12]}"
            opts = _mount_opts()
            timeout = command_timeout(cases)
            args = [
                binary,
                "run",
                "--rm",
                "--name",
                name,
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "all",
                "--security-opt",
                "no-new-privileges",
                "--user",
                "65534:65534",
                "--memory",
                "256m",
                "--pids-limit",
                "64",
                "--tmpfs",
                "/tmp:size=256m",  # noqa: S108  path is inside the container (tmpfs), not a host temp file
                "-e",
                "PYTHONDONTWRITEBYTECODE=1",
                "-v",
                f"{work}:/work:{opts}",
                "-v",
                f"{grader}:/grader:{opts}",
                image,
                *(command_argv(cases[0]) if command else ["python3", "-I", "/grader/grade.py"]),
            ]
            try:
                done = subprocess.run(  # noqa: S603  argv list, no shell; fixed container-runtime binary, no host shell
                    args, capture_output=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL
                )
            except subprocess.TimeoutExpired:
                _rm(binary, runtime, name)
                if command:
                    return command_result(cases, None, "", timed_out=True)
                return _error(f"grader timed out after {timeout}s")
    except Exception as exc:  # noqa: BLE001  # the contract is to report, not raise
        return _error(f"grading failed: {type(exc).__name__}: {exc}"[:300])
    if command:
        return command_result(cases, done.returncode, (done.stdout + done.stderr).decode("utf-8", errors="replace"))
    return parse_output(
        done.stdout.decode("utf-8", errors="replace"),
        done.stderr.decode("utf-8", errors="replace"),
        done.returncode,
        len(cases),
    )


def parse_output(stdout: str, stderr: str, returncode: int, total: int) -> dict:
    for line in reversed(stdout.strip().splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and "passed" in data and "failed" in data:
            out = {
                "passed": data["passed"],
                "failed": data["failed"],
                "total": total,
                "errors": list(data.get("errors") or [])[:20],
            }
            for key in ("grading_errors", "score"):  # python graders: cases the grader could not grade, mean score
                if key in data:
                    out[key] = data[key]
            return out
    hint = (
        " (the container could not start the grader: does the image exist and have python3 on PATH?)"
        if returncode in (125, 126, 127)
        else ""
    )
    return _error(f"no result line from the grader (exit {returncode}){hint}: {stderr.strip()[-300:]}")


def _rm(binary: str, runtime: str, name: str) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(  # noqa: S603  argv list, no shell; fixed container-runtime binary, no host shell
            [binary, "rm", "-f", "-t", "0", name] if runtime == "podman" else [binary, "rm", "-f", name],
            capture_output=True,
            timeout=30,
            check=False,
            stdin=subprocess.DEVNULL,
        )
