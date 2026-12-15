"""`maef demo`: a two-arm experiment that runs in under a minute with no network, no key, no container and no model.

What it does, all inside this process:
  1. builds a throwaway project (a temp folder, or the one `--keep` names): one agent with two arms (`plain` and
     `careful`), a demo model profile, a ~10 line experiment spec;
  2. starts the real API on 127.0.0.1 (a random port, never another address) with tokens it generates itself, and a
     real worker that answers with the built-in fake model (`adapters/demo.py`);
  3. runs the experiment through the same driver `maef experiment run` uses, grades the answers in-process
     (the demo quiz needs no container), and prints the usual report plus a short guide.

The demo never reads your configuration, project or keys: the project root, ledger and artifact folder are set to the
temp folder for the duration, every MAEF_* variable and anything that looks like a key is removed from the environment
(and put back afterwards), and the profile's credential is `none:local`.

How the demo is kept out of real runs. The `demo` dialect is not in `models.SUPPORTED_DIALECTS`, so the ordinary API
refuses a run whose profile says `api_dialect: demo` (`unsupported_dialect`), and the ordinary worker has no adapter
for it. Only `run_demo` builds a `Runs` that lists it and a worker that serves it, in this process, on the temp ledger.
No spec, API request or environment variable can switch that on. Nothing about sandboxing or real grading is relaxed:
the demo agent simply uses no sandboxed tool, and the demo family's grader is passed in by this module alone."""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any, TextIO

from .adapters.base import ModelAdapter
from .adapters.demo import DEMO_SKILL_MARKER, DemoAdapter
from .bench.families.demo import grade_answers
from .models import SUPPORTED_DIALECTS
from .project import bundled_dir

HOST = "127.0.0.1"  # the only address the demo ever binds
DEFAULT_SEEDS, DEFAULT_REPEATS = 5, 2
NOISE_LEVELS = [0, 1, 2]
DEMO_AGENT, DEMO_PROFILE, EXPERIMENT_ID = "demo-assistant", "demo-model", "demo-double-check"
HEADLINE_METRIC = "hidden_pass_rate"
_SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")

AGENT_YAML = f"""schema_version: maef.dev/v1alpha1
id: {DEMO_AGENT}
version: 0.1.0
display_name: Demo Assistant
description: Answers the demo sums quiz. Part of `maef demo`; it needs no container and no key.
capabilities: [demo]
instructions: SYSTEM.md
skills: []
tools: [read_agent_file]
mcp_servers: []
permissions:
  network_open: false
runtime:
  model_profile: {DEMO_PROFILE}
  sandbox_profile: restricted-local
  skills_mode: inline
budget:
  max_tokens: 20000
  max_duration_seconds: 60
  max_turns: 3
outputs: [report-markdown]
variants:
  careful:
    description: Adds the double-check skill.
    skills: {{add: [skills/double-check.md]}}
"""
SYSTEM_MD = "You are a demo assistant. Answer each question of the quiz you are given, one line per question.\n"
SKILL_MD = (
    "# Skill: double-check your sums\n\n"
    f"{DEMO_SKILL_MARKER}\n\n"
    "Add each question's numbers once, then add them again in a different order before you answer. "
    "Keep the answer short. (The demo's fake model looks for the marker above: it is how the two arms differ.)\n"
)
PROFILE_YAML = f"""schema_version: maef.dev/v1alpha1
id: {DEMO_PROFILE}
version: 0.1.0
display_name: MAEF demo model (fake)
vendor: maef-demo
api_dialect: demo
endpoint: {{kind: demo}}
credential_ref: none:local
pricing: {{input_usd_per_mtok: 3, output_usd_per_mtok: 15, source: "made-up price for the demo", as_of: 2026-12-15}}
"""
SPEC_YAML = """schema_version: maef.dev/v1alpha1
id: {id}
question: Does a double-check skill make the demo assistant better at sums?
arms:
  plain: {{agent: {agent}}}
  careful: {{agent: "{agent}@careful"}}
fixed: [instructions, tools, model_profile, sandbox_profile, budget]
task: {{family: demo, noise_levels: {noise}, seeds: {{start: 1, count: {seeds}}}}}
split: dev
repeats: {repeats}
metrics: [hidden_pass_rate, tokens_total, cost_usd]
"""


class DemoError(Exception):
    pass


def write_project(root: Path, *, seeds: int, repeats: int) -> Path:
    """Write the demo project into `root` and commit it (agent definitions are pinned by git revision).
    Returns the experiment spec path."""
    from .localsetup import GITIGNORE_TEXT, MARKER, MARKER_TEXT

    if shutil.which("git") is None:
        raise DemoError("git is required: agent definitions are pinned by git revision. Install git and try again.")
    files = {
        MARKER: MARKER_TEXT,
        ".gitignore": GITIGNORE_TEXT,
        f"agents/{DEMO_AGENT}/agent.yaml": AGENT_YAML,
        f"agents/{DEMO_AGENT}/SYSTEM.md": SYSTEM_MD,
        f"agents/{DEMO_AGENT}/skills/double-check.md": SKILL_MD,
        f"model-profiles/{DEMO_PROFILE}.yaml": PROFILE_YAML,
        "experiments/demo.yaml": SPEC_YAML.format(
            id=EXPERIMENT_ID, agent=DEMO_AGENT, noise=NOISE_LEVELS, seeds=seeds, repeats=repeats
        ),
    }
    files["sandbox-profiles/restricted-local.yaml"] = (
        bundled_dir() / "sandbox-profiles" / "restricted-local.yaml"
    ).read_text(encoding="utf-8")
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    ident = ["-c", "user.name=maef-demo", "-c", "user.email=demo@localhost", "-c", "commit.gpgsign=false"]
    for step in (["init", "--quiet"], ["add", "--", MARKER, ".gitignore", "agents", "sandbox-profiles", "experiments"]):
        _git(root, *step)
    _git(root, *ident, "commit", "--quiet", "-m", "maef demo project")
    return root / "experiments" / "demo.yaml"


def _git(root: Path, *args: str) -> None:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60, check=False)  # noqa: S603, S607  argv list; fixed executable
    if done.returncode != 0:
        raise DemoError(f"git {args[0]} failed: {(done.stderr or done.stdout).strip()}")


@contextlib.contextmanager
def clean_environment(root: Path) -> Generator[None]:
    """Point the project at `root` and hide everything that could leak in: every MAEF_* variable and anything named
    like a key, token or secret. Restored on exit."""
    saved = dict(os.environ)
    try:
        for name in list(os.environ):
            if name.startswith("MAEF_") or any(w in name.upper() for w in _SECRET_WORDS):
                del os.environ[name]
        os.environ.update(
            MAEF_HOME=str(root),
            MAEF_DB=str(root / "runs" / "maef.db"),
            MAEF_ARTIFACTS_DIR=str(root / "artifacts"),
            MAEF_EXECUTION_ENABLED="1",
        )
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


class _Server:
    """The real API (uvicorn) on a random loopback port, in a background thread."""

    def __init__(self, app: Any):
        import uvicorn

        self.server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=0, log_level="error", access_log=False))
        self.thread = threading.Thread(target=self.server.run, name="maef-demo-api", daemon=True)

    def start(self) -> str:
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise DemoError("the demo API did not start")
            time.sleep(0.01)
        host, port = self.server.servers[0].sockets[0].getsockname()[:2]
        if host != HOST:
            raise DemoError(f"the demo API bound {host}, not {HOST}")
        return f"http://{host}:{port}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


class _Progress(io.StringIO):
    """The driver's progress lines go here; only a one-line counter reaches the terminal."""

    def __init__(self, out: TextIO | None):
        super().__init__()
        self._out = out
        self.problems: list[str] = []

    def write(self, text: str) -> int:
        for line in text.splitlines():
            m = re.match(r"^\[(\d+)/(\d+)\] finished", line)
            if m and self._out:
                print(f"\r  run {m.group(1)} of {m.group(2)}", end="", file=self._out, flush=True)
            elif line.startswith(("error", "grading failed", "stopped")):
                self.problems.append(line)
        return super().write(text)


def demo_grader(source: str, cases: list[dict], directory: Path) -> dict:
    """Grade the demo quiz from the run's output.md. In-process, no container: only `run_demo` passes this in."""
    out = directory / "output.md"
    return grade_answers(out.read_text(encoding="utf-8") if out.exists() else "", cases)


def headline(report: dict) -> dict:
    """The comparison the demo is about: careful vs plain on the pass rate, from the dev split (the demo's split)."""
    dev = (report.get("by_split") or {}).get("dev") or {}
    for source in (dev.get("comparisons"), report.get("comparisons")):
        for c in source or []:
            if c.get("metric") == HEADLINE_METRIC:
                return c
    return {}


def hint_for(verdict: str | None, seeds: int, repeats: int) -> str | None:
    if verdict == "better":
        return None
    instances = seeds * len(NOISE_LEVELS)
    return (
        f"Hint: with {seeds} seed(s) x {repeats} repeat(s) there are only {instances} instance(s) to compare, "
        "too few to tell a real difference from luck, so MAEF says so instead of guessing. "
        f"Run `maef demo` with the defaults ({DEFAULT_SEEDS} seeds x {DEFAULT_REPEATS} repeats) to see a clear verdict."
    )


def how_to_read(report: dict, seeds: int, repeats: int) -> list[str]:
    c = headline(report)
    d = c.get("diff") or {}
    effect = (
        f"{d['mean']:+.2f} (95% interval {d['ci_low']:+.2f} to {d['ci_high']:+.2f})"
        if all(isinstance(d.get(k), (int, float)) for k in ("mean", "ci_low", "ci_high"))
        else "not measurable with this little data"
    )
    return [
        "How to read this",
        "  Arm: one version of the agent. `plain` is the agent as written; `careful` adds one skill (double-checking).",
        f"  Seeds x repeats: {seeds} seeds at {len(NOISE_LEVELS)} difficulty levels make the quizzes; "
        f"each is run {repeats} "
        "time(s) per arm, because a model can answer the same question differently each time.",
        f"  Effect: careful minus plain on the share of questions answered right is {effect}; "
        "the interval is the range the true effect probably lies in.",
        f"  Verdict: `{c.get('verdict', 'unknown')}` means " + _meaning(c.get("verdict")),
        "  (These quizzes are the `dev` split, for trying things; the report calls them descriptive. "
        "Real claims use held-out seeds.)",
    ]


def _meaning(verdict: str | None) -> str:
    return {
        "better": "the interval stays above zero and the test agrees: the extra skill really helped, not just luck.",
        "worse": "the interval stays below zero: the extra skill really hurt.",
        "within_noise": "the interval includes zero: what you see could be luck, so MAEF does not call a winner.",
        "insufficient_data": "there are fewer than two comparable instances, so nothing can be said yet.",
    }.get(verdict or "", "see docs/STATISTICS.md.")


def next_steps(root: Path | None) -> list[str]:
    folder = str(root) if root else "./maef-demo"
    first = (
        f"  1. Look around the demo project (kept):   cd {folder} && maef lint"
        if root
        else "  1. Keep the project and look around:      maef demo --keep ./maef-demo"
    )
    return [
        "Next steps",
        first,
        "  2. Try a free local model instead:        maef init --backend ollama   (in a new, empty folder)",
        f"  3. Reuse the spec in your own project:    cp {folder}/experiments/demo.yaml <project>/experiments/",
    ]


def run_demo(
    *,
    seeds: int = DEFAULT_SEEDS,
    repeats: int = DEFAULT_REPEATS,
    keep: Path | None = None,
    as_json: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
    adapter: ModelAdapter | None = None,
) -> int:
    """Run the demo and print it. Returns an exit code (0 ok)."""
    out, err = out or sys.stdout, err or sys.stderr
    if seeds < 1 or repeats < 1:
        print("error: --seeds and --repeats must be at least 1", file=err)
        return 2
    if keep is not None:
        keep = Path(keep).expanduser().resolve()
        if keep.exists() and (not keep.is_dir() or any(keep.iterdir())):
            print(f"error: {keep} exists and is not empty; give --keep a new or empty folder", file=err)
            return 1
        keep.mkdir(parents=True, exist_ok=True)
        root, temp = keep, None
    else:
        temp = tempfile.mkdtemp(prefix="maef-demo-")
        root = Path(temp).resolve()
    started = time.monotonic()
    try:
        result = _run(root, seeds, repeats, adapter, None if as_json else err)
    except DemoError as exc:
        print(f"error: {exc}", file=err)
        return 1
    finally:
        if temp is not None:
            shutil.rmtree(temp, ignore_errors=True)
    result["seconds"] = round(time.monotonic() - started, 1)
    verdict = headline(result["report"]).get("verdict")
    hint = hint_for(verdict, seeds, repeats)
    result.update(verdict=verdict, hint=hint, kept=str(keep) if keep else None)
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False), file=out)
        return 0 if not result["problems"] else 1
    print("", file=err)
    print(result["markdown"], file=out)
    print("\n".join(how_to_read(result["report"], seeds, repeats)), file=out)
    if hint:
        print(f"\n{hint}", file=out)
    print("\n" + "\n".join(next_steps(keep)), file=out)
    print(f"\nDone in {result['seconds']} s. Nothing left your machine; no key or model server was used.", file=out)
    if keep is None:
        print("The demo project was removed; add --keep DIR to keep it.", file=out)
    return 0 if not result["problems"] else 1


def _run(root: Path, seeds: int, repeats: int, adapter: ModelAdapter | None, progress_out: TextIO | None) -> dict:
    spec_path = write_project(root, seeds=seeds, repeats=repeats)
    with clean_environment(root):
        from . import main
        from .artifacts import LocalArtifactStore
        from .auth import issue_api_token, issue_worker_credential
        from .channel import LocalChannel
        from .client import HttpTransport, MaefClient
        from .credentials import Credentials
        from .experiments import project_definitions
        from .experiments.drive import run_experiment
        from .ledger import Ledger
        from .registry import ModelProfileRegistry
        from .runs import Runs
        from .worker import Worker

        ledger = Ledger.open(root / "runs" / "maef.db")
        ledger.ensure_account("default", 5_000_000)
        blobs = LocalArtifactStore(root / "artifacts")
        definitions = project_definitions(root)
        patched = {name: getattr(main, name) for name in ("ledger", "artifacts", "model_profiles", "runs", "PROJECT")}
        limit = main.token_limiter.limit
        # `demo` is accepted by THIS Runs only; main.runs in a normal API keeps SUPPORTED_DIALECTS.
        runs = Runs(
            definitions,
            ledger,
            execution_enabled=lambda: True,
            allow_dirty=lambda: False,
            supported_dialects=(*SUPPORTED_DIALECTS, "demo"),
        )
        main.ledger, main.artifacts, main.runs, main.PROJECT = ledger, blobs, runs, root
        main.model_profiles = ModelProfileRegistry(root / "model-profiles")
        main.token_limiter.limit = 100_000  # the driver polls fast; this API only ever serves this one client
        server = _Server(main.app)
        try:
            url = server.start()
            _, token = issue_api_token(ledger, "demo", ("read", "runs:write", "experiments:write"))
            issue_worker_credential(ledger, "demo-worker")
            client = MaefClient(HttpTransport(url, timeout=60, token=token))
            fake = adapter or DemoAdapter()
            worker = Worker(
                LocalChannel(ledger, artifacts=blobs),
                lambda profile: fake,
                worker_id="demo-worker",
                credentials=Credentials(),
                project_root=lambda: root,
            )

            def drain(_seconds: float = 0) -> None:
                while worker.run_once():
                    pass

            stdout, progress = io.StringIO(), _Progress(progress_out)
            if progress_out:
                print(
                    f"Running the demo: 2 arms x {seeds} seeds x {len(NOISE_LEVELS)} levels x {repeats} repeats...",
                    file=progress_out,
                )
            code = run_experiment(
                client, spec_path, yes=True, sleep=drain, grader=demo_grader, out=stdout, err=progress, poll_seconds=0
            )
            (record,) = client.experiment_list()
            report = client.experiment_report(record["id"])
            markdown = client.experiment_report_markdown(record["id"])
            detail = client.experiment_get(record["id"])
        finally:
            server.stop()
            main.ledger, main.artifacts, main.model_profiles = (
                patched[k] for k in ("ledger", "artifacts", "model_profiles")
            )
            main.runs, main.PROJECT = patched["runs"], patched["PROJECT"]
            main.token_limiter.limit = limit
    return {
        "experiment_id": record["id"],
        "api_url": url,
        "seeds": seeds,
        "repeats": repeats,
        "noise_levels": NOISE_LEVELS,
        "runs": detail["progress"]["total"],
        "exit_code": code,
        "problems": progress.problems,
        "report": report,
        "markdown": markdown,
    }
