"""`maef` command: thin argparse front-end over MaefClient. Exit codes: 0 ok, 1 failure (run failed or cancelled,
API or file error, nothing to do; the message is on stderr), 2 usage error or invalid experiment spec, 3 timeout."""

import argparse
import json
import os
import sys
from datetime import date
from importlib import metadata
from pathlib import Path
from typing import Any

from . import evals, otel
from .client import TERMINAL_STATUSES, HttpTransport, MaefClient, MaefClientError
from .project import ProjectNotFoundError, bundled_dir, project_root, source_checkout

EXIT_OK, EXIT_FAILURE, EXIT_USAGE, EXIT_TIMEOUT = 0, 1, 2, 3


def _version() -> str:
    try:
        return metadata.version("maef-control-plane")
    except metadata.PackageNotFoundError:
        return "unknown"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="maef", description="Delegate bounded tasks to MAEF agents.")
    p.add_argument("--version", action="version", version=f"maef {_version()}")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("agents", help="list available agents").add_argument("--json", action="store_true")
    a = sub.add_parser("agent", help="local agent tools (no API needed)").add_subparsers(
        dest="agent_cmd", required=True
    )
    s = a.add_parser("render", help="show the first model request of AGENT[@VARIANT] without running it")
    s.add_argument("agent", metavar="AGENT[@VARIANT]")
    s.add_argument("--task", default=None, metavar="TEXT", help="the task instruction (default: a placeholder)")
    s.add_argument("--profile", metavar="ID", help="use this model profile instead of the agent's")
    s.add_argument("--format", choices=("text", "json"), default="text", help="json: exactly the request body")
    s.add_argument(
        "--overrides",
        metavar="FILE.yaml",
        help="an inline overlay (an arm's `overrides`) applied to AGENT after its variant",
    )
    s.add_argument("--diff", metavar="OTHER_REF", help="unified diff of this render against OTHER_REF's")
    s = a.add_parser("promote", help="turn a winning experiment arm into a reviewed release draft")
    s.add_argument("experiment")
    s.add_argument("arm")
    s.add_argument("--force", action="store_true", help="promote without a clear win (needs --reason)")
    s.add_argument("--reason", default="", help="why a forced promotion was made (recorded)")
    s.add_argument("--actor", default="", help="who promotes (recorded; default $USER)")
    s.add_argument(
        "--gate-experiment",
        metavar="ID",
        help="a finished gate experiment that must pass (a release over an existing one needs a passing gate)",
    )
    s.add_argument(
        "--skip-gate", action="store_true", help="promote over an existing release without a gate (recorded as skipped)"
    )
    s.add_argument(
        "--gate-size",
        choices=("smoke", "standard", "thorough"),
        default="standard",
        help="size of the gate that runs now when there is no --gate-experiment",
    )
    s.add_argument("--task", metavar="FAMILY", help="the gate's task family (default: the release's)")
    s.add_argument("--yes", action="store_true", help="run the gate without asking")
    s = a.add_parser(
        "gate",
        help="regression gate: is a candidate revision no worse than the release? (exit 0 pass, 1 fail, 2 no verdict)",
    )
    from .gate_cli import add_arguments as _gate_arguments

    _gate_arguments(s)
    s = a.add_parser("tag", help="tag a merged release: agent/<name>/vN")
    s.add_argument("agent")
    s.add_argument("--version", type=int, help="the release to tag (default: every untagged one)")
    s = a.add_parser("info", help="released versions, digests and evidence")
    s.add_argument("agent")
    s = a.add_parser("bundle", help="package a released agent (NAME@vN) as an OCI image layout, for another install")
    s.add_argument("agent", metavar="NAME@vN")
    s.add_argument("-o", "--output", required=True, metavar="PATH", help="a new folder, or a file ending in .tar")
    s = a.add_parser("install", help="verify a bundle and unpack the agent and its components into a project")
    s.add_argument("path", metavar="PATH", help="a bundle folder or .tar")
    s.add_argument("--dir", metavar="PROJECT", help="the project to install into (default: this project)")
    s.add_argument("--force", action="store_true", help="overwrite files that differ")
    for name in ("preview", "run"):
        s = sub.add_parser(name, help=f"{name} a task (INSTRUCTION '-' reads stdin)")
        s.add_argument("agent")
        s.add_argument("instruction")
        s.add_argument("--json", action="store_true")
        s.add_argument("--max-tokens", type=int)
        s.add_argument("--max-turns", type=int)
        s.add_argument("--max-duration", type=int, metavar="SECONDS")
        if name == "run":
            s.add_argument("--revision", metavar="SHA|REF", help="run the definition committed at this revision")
            s.add_argument("--wait", action="store_true", help="follow events and print the result")
            s.add_argument("--timeout", type=float, default=600, metavar="SECONDS")
            s.add_argument(
                "--no-lock",
                action="store_true",
                help="dev only: run an agent with components without a matching maef.lock (recorded in the manifest)",
            )
    for name in ("status", "cancel", "artifacts", "result"):
        s = sub.add_parser(name)
        s.add_argument("run_id")
        s.add_argument("--json", action="store_true")
    s = sub.add_parser("events", help="print run events")
    s.add_argument("run_id")
    s.add_argument("--follow", action="store_true")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("get", help="download an artifact by digest")
    s.add_argument("digest")
    s.add_argument("-o", "--output", required=True)
    s.add_argument("--force", action="store_true")
    s = sub.add_parser("decide", help="ask a decision model typed questions about a state")
    s.add_argument("profile")
    s.add_argument("--state", required=True, metavar="@FILE|TEXT", help="@file.json (JSON is parsed) or literal text")
    s.add_argument(
        "--question",
        action="append",
        required=True,
        metavar="NAME:TYPE:INSTRUCTIONS[:OPTIONS]",
        help="choice: opt1=desc,opt2=desc; score: level0,level1,...; noul: [true=desc,false=desc]",
    )
    s.add_argument("--max-tokens", type=int)
    s.add_argument("--wait", action="store_true", help="follow events and print the answers")
    s.add_argument("--timeout", type=float, default=600, metavar="SECONDS")
    s.add_argument("--json", action="store_true")
    r = sub.add_parser("runs", help="search runs").add_subparsers(dest="runs_cmd", required=True)
    s = r.add_parser("search", help="runs matching the filters, newest first (filters combine with AND)")
    _search_args(s)
    s.add_argument("--arm", metavar="NAME", help="the experiment arm the run filled")
    s.add_argument("--experiment", metavar="ID", help="runs of this experiment")
    s.add_argument(
        "--ending",
        metavar="agent|infrastructure|configuration|REASON",
        help="how the run ended: an ending class or a terminal reason (its base also matches reason:detail)",
    )
    s.add_argument("--json", action="store_true")
    sub.add_parser("mcp", help="run the stdio MCP gateway")
    s = sub.add_parser("api", help="run the API server for this project (set MAEF_EXECUTION_ENABLED=1 to allow runs)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--ssl-certfile", help="serve https with this certificate (a non-loopback --host needs TLS)")
    s.add_argument("--ssl-keyfile", help="private key for --ssl-certfile")
    sub.add_parser("worker", help="run a worker (needs MAEF_WORKER_CREDENTIAL; see `maef admin worker create`)")
    o = sub.add_parser("otel", help="OpenTelemetry export of finished runs").add_subparsers(
        dest="otel_cmd", required=True
    )
    s = o.add_parser("export", help="send finished runs to an OTLP/HTTP collector as traces (idempotent)")
    s.add_argument(
        "--endpoint",
        metavar="URL",
        default=os.environ.get("MAEF_OTLP_ENDPOINT"),
        help="collector base URL (default: MAEF_OTLP_ENDPOINT); posts to URL/v1/traces",
    )
    s.add_argument(
        "--headers-ref",
        metavar="env:NAME",
        default=os.environ.get("MAEF_OTLP_HEADERS_REF"),
        help="credential ref whose value is Name=value,Name2=value2",
    )
    s.add_argument("--allow-private", action="store_true", help="allow a private-network endpoint")
    s.add_argument("--since", metavar="ISO", help="only runs created at or after this timestamp")
    s.add_argument("--run", metavar="ID", help="export only this run")
    s.add_argument("--json", action="store_true")
    e = sub.add_parser("eval", help="golden-task evals").add_subparsers(dest="eval_cmd", required=True)
    s = e.add_parser("run", help="run a suite (evals/<name>.yaml or a path), optionally across revisions")
    s.add_argument("suite")
    s.add_argument("--revision", action="append", metavar="SHA|REF", help="repeat to compare revisions")
    s.add_argument("--timeout", type=float, default=600, metavar="SECONDS", help="per task")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", metavar="FILE", help="write the markdown report here")
    _bench_parser(sub)
    s = sub.add_parser(
        "demo",
        help="try MAEF in about a minute: a two-arm experiment on a built-in fake model (no network, key or container)",
    )
    s.add_argument("--seeds", type=int, default=5, metavar="N", help="task seeds per difficulty level (default 5)")
    s.add_argument("--repeats", type=int, default=2, metavar="N", help="runs of each arm on each task (default 2)")
    s.add_argument("--keep", metavar="DIR", help="keep the demo project in this new or empty folder")
    s.add_argument("--json", action="store_true", help="print the result and the full report as JSON")
    s = sub.add_parser(
        "init", help="set up a fully local install: local-default model profile, artifacts dir, SQLite ledger"
    )
    s.add_argument("--backend", choices=("ollama", "lmstudio", "openrouter"), default="ollama")
    s.add_argument("--model-id", help="model name as the local server knows it (default from the example)")
    s.add_argument(
        "--base-url",
        help="OpenAI-compatible URL (default localhost); a non-loopback host enables allow_private_network",
    )
    s.add_argument("--force", action="store_true", help="overwrite an existing model-profiles/local-default.yaml")
    s.add_argument("--json", action="store_true")
    a = sub.add_parser("admin", help="bootstrap tokens and worker credentials (local, uses MAEF_DB directly)")
    admin_sub = a.add_subparsers(dest="admin_cmd", required=True)
    t = admin_sub.add_parser("token", help="API tokens").add_subparsers(dest="action", required=True)
    s = t.add_parser("create", help="print a new API token once")
    s.add_argument("--name", required=True)
    s.add_argument("--ttl", metavar="30d|12h|90m", help="token expires after this long (default: never)")
    s.add_argument(
        "--scopes",
        required=True,
        metavar="a,b",
        help="comma list of: read, runs:write, decisions:write, experiments:write, authoring, admin "
        "(admin implies all)",
    )
    t.add_parser("list")
    t.add_parser("revoke").add_argument("id")
    w = admin_sub.add_parser("worker", help="worker credentials").add_subparsers(dest="action", required=True)
    w.add_parser("create", help="print a new worker credential once").add_argument("--id", required=True)
    w.add_parser("list")
    w.add_parser("revoke").add_argument("id")
    ac = admin_sub.add_parser("account", help="token budget accounts").add_subparsers(dest="action", required=True)
    s = ac.add_parser("reset", help="start a new period: zero the account's spent tokens (audited)")
    s.add_argument("id", nargs="?", default="default")
    s.add_argument("--force", action="store_true", help="reset even while runs hold a reservation")
    s = sub.add_parser("lint", help="validate definition files (default: this repository)")
    s.add_argument("paths", nargs="*", metavar="PATH")
    s.add_argument(
        "--strict", action="store_true", help="treat a missing model profile in an experiment spec as an error"
    )
    s = sub.add_parser("doctor", help="check the first-run setup: project, model server, containers, API port, tokens")
    s.add_argument("--containers", action="store_true", help="also run a tiny container to test the runtime")
    s.add_argument("--remote", action="store_true", help="also probe a model profile that points at a remote host")
    s.add_argument("--json", action="store_true")
    e = sub.add_parser(
        "experiment",
        help="experiments: validate, plan and estimate are local; run, status, report, list and stop use the API",
    )
    exp_sub = e.add_subparsers(dest="experiment_cmd", required=True)
    s = exp_sub.add_parser("validate", help="check a spec file against the project's definitions")
    s.add_argument("spec", metavar="SPEC.yaml")
    s = exp_sub.add_parser(
        "new", help="define an experiment from a question (prompt, model, skill, setting or harness), then run it"
    )
    from .experiment_new import add_arguments as _new_arguments

    _new_arguments(s)
    s = exp_sub.add_parser("plan", help="validate, then list the runs the spec expands to")
    s.add_argument("spec", metavar="SPEC.yaml")
    s.add_argument("--json", action="store_true")
    s.add_argument("--power-from", metavar="ID", help="experiment to take variance components from, for the MDE")
    s = exp_sub.add_parser("power", help="how many seeds x repeats a comparison needs, from a pilot's variance")
    s.add_argument("--experiment", required=True, metavar="ID", help="the pilot experiment (in this project's ledger)")
    s.add_argument("--metric", required=True, metavar="NAME")
    s.add_argument("--effect", required=True, type=float, metavar="D", help="difference to detect, in metric units")
    s.add_argument("--alpha", type=float, default=0.05)
    s.add_argument("--power", type=float, default=0.8, help="target power")
    s.add_argument("--json", action="store_true")
    s = exp_sub.add_parser("estimate", help="validate, then estimate what the experiment will cost")
    s.add_argument("spec", metavar="SPEC.yaml")
    s.add_argument("--json", action="store_true")
    s = exp_sub.add_parser("run", help="create an experiment from a spec (or --resume one) and drive it to the end")
    s.add_argument("spec", nargs="?", metavar="SPEC.yaml")
    s.add_argument("--resume", metavar="ID", help="continue an existing experiment (no spec argument)")
    s.add_argument("--yes", action="store_true", help="skip the cost confirmation")
    s.add_argument("--concurrency", type=int, default=1, metavar="N")
    s.add_argument("--timeout", type=float, metavar="SECONDS", help="stop submitting after this long (exit 3)")
    s.add_argument("--no-grade", action="store_true", help="do not grade finished runs here")
    s.add_argument("--max-attempts", type=int, default=3, metavar="N", help="attempts per slot lost to infrastructure")
    s.add_argument(
        "--use-test-split", action="store_true", help="acknowledge a plan that includes held-out test-split seeds"
    )
    s.add_argument("--reason", metavar="TEXT", help="why the test split is used (required with --use-test-split)")
    s.add_argument(
        "--no-lock",
        action="store_true",
        help="dev only: do not require maef.lock for arms whose agent declares components (recorded in the manifest)",
    )
    s = exp_sub.add_parser("stop", help="stop an experiment: a running driver submits nothing more (resumable)")
    s.add_argument("id")
    s.add_argument("--reason", metavar="TEXT")
    s = exp_sub.add_parser("status", help="progress, spend and ETA of an experiment")
    s.add_argument("id")
    s.add_argument("--json", action="store_true")
    s = exp_sub.add_parser("report", help="the statistical report: paired comparisons, intervals, losses, cost")
    s.add_argument("id")
    s.add_argument("--format", choices=("md", "json"), default="md", help="markdown (default) or JSON")
    s = exp_sub.add_parser(
        "attribute",
        help="which factor moved a metric: effects, interactions, variance shares (needs the stats extra)",
    )
    s.add_argument("id")
    s.add_argument("--metric", required=True, metavar="NAME")
    s.add_argument("--format", choices=("text", "json"), default="text")
    s = exp_sub.add_parser("results", help="the runs as one table: csv (default), jsonl or parquet")
    s.add_argument("id")
    s.add_argument("--format", choices=("csv", "jsonl", "parquet"), default="csv")
    s.add_argument("-o", "--output", metavar="FILE", help="write to FILE instead of stdout (parquet needs it)")
    s = exp_sub.add_parser("export", help="write a self-contained bundle of an experiment (folder or .tar.gz)")
    s.add_argument("id")
    s.add_argument("-o", "--output", required=True, metavar="DIR|FILE.tar.gz")
    s.add_argument("--allow-running", action="store_true", help="export an experiment that is still running")
    s.add_argument("--redact", action="store_true", help="replace secret values found in runs with [REDACTED]")
    s.add_argument("--author-name", metavar="NAME", help="name the person in ro-crate-metadata.json and CITATION.cff")
    s.add_argument("--author-orcid", metavar="ID", help="the author's ORCID iD (needs --author-name)")
    s.add_argument("--author-affiliation", metavar="ORG", help="the author's affiliation (needs --author-name)")
    s.add_argument("--license", metavar="SPDX|URL", help="licence of the bundle (default: the project's licence)")
    s = exp_sub.add_parser("list", help="stored experiments, newest first (filters combine with AND)")
    _search_args(s)
    s.add_argument("--json", action="store_true")
    m = sub.add_parser("metrics", help="the metric registry: list metrics, rescore runs").add_subparsers(
        dest="metrics_cmd", required=True
    )
    s = m.add_parser("list", help="the latest version of each registered metric")
    s.add_argument("--json", action="store_true")
    s.add_argument("--markdown", action="store_true", help="a Markdown table (the one in docs/BENCHMARKS.md)")
    s = m.add_parser("rescore", help="score a run or an experiment's runs again with the current metric versions")
    target = s.add_mutually_exclusive_group(required=True)
    target.add_argument("--run", metavar="ID")
    target.add_argument("--experiment", metavar="ID")
    s.add_argument("--metric", action="append", metavar="NAME", help="only this metric (repeatable)")
    s = sub.add_parser("schema", help="JSON Schemas of the definition formats")
    schema_sub = s.add_subparsers(dest="schema_cmd", required=True)
    s = schema_sub.add_parser("export", help="write schemas/*.schema.json")
    s.add_argument("--check", action="store_true", help="exit 1 if committed files differ; write nothing")
    s.add_argument("--dir", metavar="DIR", help="target directory (default: schemas/ in this repository)")
    t = sub.add_parser("task", help="bring-your-own-task suites: new, lint, preview, import").add_subparsers(
        dest="task_cmd", required=True
    )
    from .task_cli import GRADER_CHOICES, IMPORT_GRADERS

    s = t.add_parser("new", help="scaffold tasks/ID/task.yaml and cases.jsonl")
    s.add_argument("id")
    s.add_argument("--grader", choices=GRADER_CHOICES, default="exact")
    s.add_argument("--dir", metavar="DIR", help="tasks folder (default: tasks/ in the project)")
    s = t.add_parser("lint", help="check a suite (id or folder) and list every problem with file, line and a fix")
    s.add_argument("target", metavar="ID|PATH")
    s.add_argument("--dir", metavar="DIR", help="tasks folder (default: tasks/ in the project)")
    s.add_argument("--json", action="store_true")
    s = t.add_parser("preview", help="show the exact task text an agent gets for a seed, and the expected answers")
    s.add_argument("target", metavar="ID|PATH")
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--noise", type=int, default=0, metavar="LEVEL")
    s.add_argument("--dir", metavar="DIR", help="tasks folder (default: tasks/ in the project)")
    s = t.add_parser("import", help="make a suite from a local CSV or JSONL file, or an Inspect AI task (--inspect)")
    s.add_argument("id_arg", metavar="id", nargs="?", help="suite id (with --inspect, default: the task name)")
    s.add_argument("file", metavar="FILE", nargs="?")
    s.add_argument(
        "--input",
        metavar="COL[,COL...]",
        help="columns that become prompt fields (required without --inspect)",
    )
    s.add_argument("--expected", metavar="COL", help="column with the expected answer (required without --inspect)")
    s.add_argument("--id", metavar="COL", help="column holding the case id")
    s.add_argument("--tags", metavar="COL", help="column of tags separated by ; or |")
    s.add_argument("--grader", choices=(*IMPORT_GRADERS, "command"), default="exact")
    s.add_argument("--delimiter", default=",", help="CSV delimiter (default comma)")
    s.add_argument(
        "--inspect",
        metavar="TASK",
        help="import an Inspect AI task instead (inspect_evals/<task> or a local .py); needs the inspect extra",
    )
    s.add_argument("--limit", type=int, metavar="N", help="with --inspect: keep only the first N cases")
    s.add_argument(
        "--first-target", action="store_true", help="with --inspect: keep the first target when a case accepts several"
    )
    s.add_argument("--sandbox", metavar="PROFILE", help="with --inspect: record this sandbox profile in source:")
    s.add_argument("--force", action="store_true", help="overwrite an existing suite folder's two files")
    s.add_argument("--dir", metavar="DIR", help="tasks folder (default: tasks/ in the project)")
    c = sub.add_parser("component", help="versioned components: content digests and lint").add_subparsers(
        dest="component_cmd", required=True
    )
    s = c.add_parser("digest", help="print the sha256 digest of a component folder")
    s.add_argument("path")
    s = c.add_parser("lint", help="validate a component folder and check its version is immutable in the project")
    s.add_argument("path")
    s.add_argument("--root", metavar="DIR", help="project root to check against (default: the current project)")
    s = sub.add_parser("push", help="push a component or agent folder to an OCI registry as an artifact")
    s.add_argument("path", metavar="PATH", help="a component folder, or an agent folder (or its agent.yaml)")
    s.add_argument("target", metavar="REGISTRY/REPO:TAG")
    s.add_argument(
        "--sign", action="store_true", help="sign the pushed artifact with cosign and attach SLSA provenance"
    )
    s.add_argument("--key", metavar="FILE", help="the cosign private key (default: cosign.key)")
    s.add_argument("--plain-http", action="store_true", help="use http, not https (a local Zot)")
    s = sub.add_parser("pull", help="pull an OCI artifact, verify it, and write it into the project")
    s.add_argument("reference", metavar="REGISTRY/REPO:TAG|@DIGEST")
    s.add_argument(
        "--dest", metavar="DIR", help="exact destination folder (default: components/<kind>/<name>, agents/<id>)"
    )
    s.add_argument("--root", metavar="DIR", help="project root (default: the current project)")
    s.add_argument("--cache", metavar="DIR", help="blob cache (default: $MAEF_CACHE_DIR, else ~/.cache/maef/oci)")
    s.add_argument("--plain-http", action="store_true", help="use http, not https (a local Zot)")
    s = sub.add_parser("lock", help="resolve component references to exact digests in maef.lock")
    s.add_argument(
        "--upgrade",
        nargs="*",
        metavar="REF",
        help="move the named references (all when none are named) to the newest local version within the constraint",
    )
    s.add_argument("--check", action="store_true", help="exit 1 if maef.lock is stale or missing; write nothing")
    s = sub.add_parser("plan", help="show what would change (registry, state, lock), like terraform plan")
    s.add_argument("--repo", metavar="REGISTRY/REPO", help="also read the registry, and push there on apply")
    s.add_argument("-out", "--out", metavar="FILE", help="save the plan for `maef apply`")
    s.add_argument(
        "--detailed-exitcode", action="store_true", help="exit 2 when there are changes, 0 when none, 1 on error"
    )
    s.add_argument("--plain-http", action="store_true", help="use http, not https (a local Zot)")
    s = sub.add_parser("apply", help="apply a saved plan: push versions, refresh the lock, record the state")
    s.add_argument("plan", metavar="PLAN", nargs="?", default="maef.plan.json")
    s.add_argument("--plain-http", action="store_true", help="use http, not https (a local Zot)")
    st = sub.add_parser("state", help="what this project has published").add_subparsers(dest="state_cmd", required=True)
    st.add_parser("list", help="every recorded artifact")
    s = st.add_parser("show", help="one address: digest, reference, aliases, experiments, runs")
    s.add_argument("address", metavar="ADDRESS", help="component/<kind>/<name> or agent/<id>")
    pl = sub.add_parser("plugin", help="Claude Code plugins: import them as components").add_subparsers(
        dest="plugin_cmd", required=True
    )
    s = pl.add_parser("import", help="import a Claude Code plugin folder as a plugin component")
    s.add_argument("path")
    s.add_argument("--name", help="the component name (default: the plugin's name)")
    s.add_argument("--version", help="the component version, semver (default: the plugin's version)")
    s.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="SERVER=ID@VERSION",
        help="map a .mcp.json server to a project MCP server (repeatable)",
    )
    s.add_argument("--dry-run", action="store_true", help="print what would happen, write nothing")
    s.add_argument("--root", metavar="DIR", help="project root (default: the current project)")
    a = sub.add_parser("alias", help="registry aliases: movable pointers, moved with evidence").add_subparsers(
        dest="alias_cmd", required=True
    )
    s = a.add_parser("set", help="move an alias to an artifact, with an experiment as evidence")
    s.add_argument("agent")
    s.add_argument("alias", help="champion, candidate, or a name you define")
    s.add_argument("--to", required=True, metavar="REF", help="REGISTRY/REPO:TAG, or @sha256:... (with --repo)")
    s.add_argument("--repo", metavar="REGISTRY/REPO", help="the repository, when --to is a bare digest")
    s.add_argument("--evidence", required=True, metavar="EXPERIMENT", help="the experiment whose report justifies it")
    s.add_argument("--arm", help="the experiment arm the new target corresponds to")
    s.add_argument("--force", action="store_true", help="move without sufficient evidence (needs --reason)")
    s.add_argument("--reason", default="", help="why a forced move was made (recorded)")
    s.add_argument("--actor", default="", help="who moves it (recorded; default $USER)")
    s.add_argument("--plain-http", action="store_true", help="use http, not https (a local Zot)")
    s = a.add_parser("show", help="print where an alias points")
    s.add_argument("agent")
    s.add_argument("alias")
    s.add_argument("--repo", required=True, metavar="REGISTRY/REPO")
    s.add_argument("--plain-http", action="store_true", help="use http, not https (a local Zot)")
    s = a.add_parser("history", help="each move of an alias, with its evidence")
    s.add_argument("agent")
    s.add_argument("alias")
    d = sub.add_parser("draft", help="Git-backed definition drafts (server: MAEF_AUTHORING_ENABLED=1)")
    draft_sub = d.add_subparsers(dest="draft_cmd", required=True)
    s = draft_sub.add_parser("new", help="start a draft of AGENT, or of a new agent with --new-agent")
    s.add_argument("agent", nargs="?")
    s.add_argument("--new-agent", metavar="ID")
    s.add_argument("--json", action="store_true")
    s = draft_sub.add_parser("write", help="replace a file from FILE or stdin ('-')")
    s.add_argument("draft_id")
    s.add_argument("path", help="repo-relative, e.g. agents/<agent>/SYSTEM.md")
    s.add_argument("file", nargs="?", default="-")
    s = draft_sub.add_parser("review", help="show the diff, permission changes and lint findings")
    s.add_argument("draft_id")
    s.add_argument("--json", action="store_true")
    s = draft_sub.add_parser("publish", help="commit the draft on its branch (no merge, no push)")
    s.add_argument("draft_id")
    s.add_argument("-m", "--message", required=True)
    s.add_argument("--json", action="store_true")
    s = draft_sub.add_parser("discard")
    s.add_argument("draft_id")
    draft_sub.add_parser("list").add_argument("--json", action="store_true")
    return p


def _bench_parser(sub) -> None:
    b = sub.add_parser("bench", help="benchmark task families (docs/BENCHMARKS.md)").add_subparsers(
        dest="bench_cmd", required=True
    )
    for name, helptext in (
        ("variant", "print the task for one seed and noise level"),
        ("run", "run one variant against an agent, then grade and report"),
        ("report", "grade and report an existing run"),
    ):
        s = b.add_parser(name, help=helptext)
        if name == "report":
            s.add_argument("run_id")
        s.add_argument("--family", default="bowling")
        s.add_argument("--seed", type=int, default=0)
        s.add_argument("--noise", type=int, default=0, help="0 = the canonical task; higher perturbs more")
        if name == "variant":
            s.add_argument("--json", action="store_true", help="print the variant and hidden cases")
        else:
            s.add_argument("--out", default="bench-results")
        if name == "run":
            s.add_argument("--agent", default="tdd-engineer")
            s.add_argument("--timeout", type=float, default=1800, metavar="SECONDS")
    s = b.add_parser("replay", help="replay a recorded run turn by turn (a run id, or a run directory)")
    s.add_argument("target", metavar="RUN_ID|DIR")
    s.add_argument("--json", action="store_true", help="machine-readable turns (schema in CONTRACTS.md)")
    s.add_argument("--full", action="store_true", help="do not truncate long texts and tool output")


def _bench(client_factory, args) -> int:
    from .bench.families import FAMILIES

    if args.bench_cmd == "replay":
        from .bench import replay

        local = Path(args.target).is_dir()
        if not local and "/" in args.target:
            _err(f"{args.target!r} is not a run directory; pass a run id or an existing directory")
            return EXIT_USAGE
        data = replay.build(replay.load(args.target, None if local else client_factory()))
        print(
            json.dumps(data, indent=2, ensure_ascii=False) if args.json else replay.render(data, full=args.full),
            end="" if not args.json else "\n",
        )
        return EXIT_OK

    family = FAMILIES.get(args.family)
    if family is None:
        _err(f"unknown family {args.family!r}; known: {', '.join(FAMILIES)}")
        return EXIT_USAGE
    if args.bench_cmd == "variant":
        v = family.sample(args.seed, args.noise)
        if args.json:
            print(json.dumps({"variant": v.model_dump(), "cases": family.hidden_cases(v)}, indent=2))
        else:
            print(family.render_task(v))
        return EXIT_OK
    from .bench import runner

    client = client_factory()
    if args.bench_cmd == "run":
        rep = runner.run_bench(
            client,
            family,
            args.seed,
            args.noise,
            args.agent,
            Path(args.out),
            args.timeout,
            on_event=lambda e: _err(_event_line(e)),
        )
    else:
        rep = runner.report_existing(client, args.run_id, family, args.seed, args.noise, Path(args.out))
    print((Path(args.out) / rep["run_id"] / "report.md").read_text(encoding="utf-8"))
    return EXIT_OK if rep["status"] == "succeeded" else EXIT_FAILURE


def _budget(args) -> dict | None:
    b = {
        k: v
        for k, v in (
            ("max_tokens", args.max_tokens),
            ("max_turns", args.max_turns),
            ("max_duration_seconds", args.max_duration),
        )
        if v is not None
    }
    return b or None


def _event_line(event: dict) -> str:
    payload = json.dumps(event.get("payload") or {}, separators=(",", ":"), ensure_ascii=False)
    if len(payload) > 100:
        payload = payload[:97] + "..."
    return f"{event.get('seq', '?'):>4} {event.get('type', '?')} {'' if payload == '{}' else payload}".rstrip()


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _out(args, value, text: str) -> None:
    print(json.dumps(value, indent=2) if args.json else text)


def _print_event(args, event: dict) -> None:
    print(json.dumps(event) if args.json else _event_line(event), flush=True)


def _run(client: MaefClient, args) -> int:
    instruction = sys.stdin.read() if args.instruction == "-" else args.instruction
    if not instruction.strip():
        _err("instruction is empty")
        return EXIT_USAGE
    if args.cmd == "preview":
        preview = client.preview(args.agent, instruction, _budget(args))
        _out(
            args,
            preview,
            f"{preview['agent_id']}: {preview['model_profile']} / {preview['sandbox_profile']}, "
            f"budget {preview['effective_budget']}",
        )
        return EXIT_OK
    extra: dict[str, Any] = {"no_lock": True} if args.no_lock else {}
    run = client.submit(args.agent, instruction, _budget(args), args.revision, **extra)
    run_id = run["run_id"]
    if not args.wait:
        _out(args, run, f"{run_id} {run['status']}")
        return EXIT_OK
    _err(f"run {run_id}")
    final = client.wait(run_id, args.timeout, on_event=lambda e: _err(_event_line(e)))
    if final["status"] not in TERMINAL_STATUSES:
        _err(f"timed out after {args.timeout:g}s; run {run_id} is still {final['status']}")
        if args.json:
            print(json.dumps({"run_id": run_id, "status": final["status"]}))
        return EXIT_TIMEOUT
    text = client.result_text(run_id)
    if args.json:
        print(
            json.dumps(
                {
                    "run_id": run_id,
                    "status": final["status"],
                    "terminal_reason": final.get("terminal_reason"),
                    "tokens_used": final.get("tokens_used"),
                    "result": text,
                }
            )
        )
    elif text is not None:
        print(text)
    if final["status"] != "succeeded":
        _run_failed(final)
        return EXIT_FAILURE
    return EXIT_OK


def parse_question(spec: str) -> tuple[str, dict]:
    """NAME:TYPE:INSTRUCTIONS[:OPTIONS] -> (name, question). Instructions cannot contain ':'; options
    are comma separated (choice/noul: key=description pairs, score: ordered level descriptions)."""
    parts = spec.split(":", 3)
    if len(parts) < 3 or not all(p.strip() for p in parts[:3]):
        raise ValueError(f"bad --question {spec!r}: expected NAME:TYPE:INSTRUCTIONS[:OPTIONS]")
    name, kind, instructions = (p.strip() for p in parts[:3])
    question: dict = {"type": kind, "instructions": instructions}
    options = parts[3].strip() if len(parts) == 4 else ""
    if options:
        items = [o.strip() for o in options.split(",") if o.strip()]
        if kind == "score":
            question["criteria"] = items
        else:
            pairs = [i.partition("=") for i in items]
            question["criteria"] = {k.strip(): v.strip() or k.strip() for k, _, v in pairs}
    return name, question


def _decision_state(text: str):
    if not text.startswith("@"):
        return text
    raw = Path(text[1:]).read_text(encoding="utf-8")
    try:
        value = json.loads(raw)
    except ValueError:
        return raw
    return value if isinstance(value, dict | list) else raw


def _decide(client: MaefClient, args) -> int:
    try:
        questions = dict(parse_question(q) for q in args.question)
    except ValueError as exc:
        _err(str(exc))
        return EXIT_USAGE
    run = client.decide(args.profile, _decision_state(args.state), questions, args.max_tokens)
    run_id = run["run_id"]
    if not args.wait:
        _out(args, run, f"{run_id} {run['status']}")
        return EXIT_OK
    _err(f"run {run_id}")
    final = client.wait(run_id, args.timeout, on_event=lambda e: _err(_event_line(e)))
    if final["status"] not in TERMINAL_STATUSES:
        _err(f"timed out after {args.timeout:g}s; run {run_id} is still {final['status']}")
        return EXIT_TIMEOUT
    answers = client.answers(run_id)
    if answers is not None:
        print(
            json.dumps(
                {"run_id": run_id, "status": final["status"], "tokens_used": final.get("tokens_used"), **answers}
            )
            if args.json
            else json.dumps(answers, indent=2)
        )
    if final["status"] != "succeeded":
        _run_failed(final)
        return EXIT_FAILURE
    return EXIT_OK


def _doctor(args) -> int:
    from .doctor import exit_code, render, run_doctor, to_json

    checks = run_doctor(containers=args.containers, remote=args.remote)
    print(to_json(checks) if args.json else render(checks))
    return exit_code(checks)


def _run_failed(final: dict) -> None:
    reason = str(final.get("terminal_reason"))
    _err(f"run {final['status']}: {reason}")
    if reason.startswith(("mcp_unavailable", "sandbox_unavailable")):
        _err("hint: the container runtime failed; run `maef doctor --containers` (see `maef events <run_id>`)")


def _lint(args) -> int:
    from .lint import lint_experiments, lint_repo, lint_task_suites

    roots = ("agents", "sandbox-profiles", "mcp-servers", "model-profiles", "experiments", "tasks")
    errors = 0
    for raw in args.paths or [str(project_root())]:
        path = Path(raw).resolve()
        top = next((p for p in (path, *path.parents) if any((p / r).is_dir() for r in roots)), None)
        if top is None or not path.exists():
            _err(f"{raw}: nothing to lint")
            errors += 1
            continue
        # Experiment specs are linted beside, not inside, lint_repo: they need the model profiles, which a
        # clean checkout lacks, and lint_repo stays clean there.
        for finding in [*lint_repo(top), *lint_experiments(top, strict=args.strict), *lint_task_suites(top)]:
            if (top / finding.path).resolve().is_relative_to(path) or path == top:
                print(f"{os.path.relpath(top / finding.path)}: " + str(finding).partition(": ")[2])
                errors += finding.severity == "error"
    return EXIT_FAILURE if errors else EXIT_OK


def _load_overrides(path: str):
    """The overlay in a YAML (or JSON) file; RenderError when it is unreadable or not a valid overlay."""
    import yaml
    from pydantic import ValidationError

    from .models import Variant
    from .render import RenderError

    try:
        return Variant.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {})
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        raise RenderError(
            f"--overrides {path}: {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
        ) from None


def _agent_release(args, client=None) -> int:
    from .artifacts import default_artifact_store
    from .gitrepo import GitError
    from .release import ReleaseError, info, promote, tag_release

    root = project_root()
    try:
        if args.agent_cmd == "promote":
            ledger = _open_ledger()
            if ledger is None:
                _err("error: no ledger yet: a promotion reads the experiment record")
                return EXIT_FAILURE
            artifacts = default_artifact_store()
            promotion = promote(
                root,
                args.experiment,
                args.arm,
                ledger=ledger,
                artifacts=artifacts,
                force=args.force,
                reason=args.reason,
                actor=args.actor or os.environ.get("USER", ""),
                gate=_promote_gate(args, client, root, ledger, artifacts),
                skip_gate=args.skip_gate,
            )
            lines = promotion.lines()
        elif args.agent_cmd == "tag":
            lines = tag_release(root, args.agent, args.version)
        else:
            lines = info(root, args.agent)
    except (ReleaseError, GitError) as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    for line in lines:
        print(line)
    return EXIT_OK


def _promote_gate(args, client, root, ledger, artifacts):
    """What `promote` calls to get a gate result for the arm it promotes: evaluate `--gate-experiment`, or run the
    gate now (the arm's definition at HEAD against the newest release)."""
    from . import gate, gate_cli

    margins = gate.build_margins()

    def check(agent_ref: str, arm) -> gate.GateResult:
        if args.gate_experiment:
            return gate.evaluate_ledger(ledger, artifacts, args.gate_experiment, margins)
        agent = agent_ref.split("@")[0]
        released_rev, _ = gate.released_revision(root, agent)
        overrides = arm.overrides.model_dump(mode="json", exclude_unset=True) if arm.overrides is not None else None
        target = gate.GateTarget(agent_ref, gate.candidate_revision(root, "HEAD"), overrides)
        experiment_id = gate_cli.plan_and_run(
            client or MaefClient(HttpTransport()), root, agent, released_rev, target, margins,
            size=args.gate_size, family=args.task, yes=args.yes, no_run=False, history=_history_lookup(),
        )  # fmt: skip
        if experiment_id is None:
            raise gate.GateError("the gate was not run, so there is no verdict")
        return gate.evaluate_ledger(ledger, artifacts, experiment_id, margins)

    return check


def _agent_render(args) -> int:
    from .experiments import project_definitions
    from .render import DEFAULT_TASK, RenderError, render_agent, render_json, render_text, unified_diff

    definitions = project_definitions(project_root())
    task = DEFAULT_TASK if args.task is None else args.task
    show = render_json if args.format == "json" else render_text
    try:
        overrides = _load_overrides(args.overrides) if args.overrides else None
        first = render_agent(definitions, args.agent, task, args.profile, overrides)
        other = render_agent(definitions, args.diff, task, args.profile) if args.diff else None
    except RenderError as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    if other is None:
        print(show(first))
        for note in first.notes if args.format == "json" else ():
            _err(f"note: {note}")
        return EXIT_OK
    diff = unified_diff(show(first), show(other), args.agent, args.diff)
    print(diff if diff else "(no differences)", file=sys.stdout if diff else sys.stderr)
    return EXIT_OK


def _experiment(args) -> int:
    from .experiments import differing_factors, load_spec_file, plan_runs, project_definitions

    if args.experiment_cmd == "power":
        return _experiment_power(args)
    result = load_spec_file(args.spec, project_definitions(project_root()))
    if result.errors or result.spec is None:
        for error in result.errors:
            _err(str(error))
        return EXIT_USAGE
    spec = result.spec
    runs = plan_runs(spec)
    if args.experiment_cmd == "estimate":
        return _experiment_estimate(args, spec, result.arms)
    if args.experiment_cmd == "validate":
        print(f"ok: {spec.id} ({len(spec.arms)} arms, {len(runs)} runs; splits: {_split_counts(spec, runs)})")
        return EXIT_OK
    differing = differing_factors(result.arms)
    arms = {name: arm.agent for name, arm in spec.arms.items()}
    if args.json:
        value = {
            "id": spec.id,
            "question": spec.question,
            "arms": arms,
            "differing_factors": differing,
            "runs": [
                {"arm": r.arm, "seed": r.seed, "noise": r.noise, "repeat": r.repeat, "split": r.split} for r in runs
            ],
            "count": len(runs),
            "split_counts": _split_counts(spec, runs, as_dict=True),
        }
        if spec.design == "factorial":
            value["design"] = _factorial_json(spec)
        print(json.dumps(value, indent=2))
        return EXIT_OK
    print(f"experiment: {spec.id}")
    print(f"question: {spec.question}")
    print("arms:")
    for name, agent in arms.items():
        print(f"  {name}: {agent}")
    print(f"factors under test: {', '.join(differing) or 'none'}")
    if spec.design == "factorial":
        print(_factorial_text(spec))
    print(f"runs: {len(runs)}")
    print(f"splits (runs): {_split_counts(spec, runs)}")
    if not spec.uses_splits and (legacy := {r.seed for r in runs if r.split == "test"}):
        from .experiments import splits as split_rules

        print(split_rules.unguarded_test_warning(len(legacy), len({r.seed for r in runs})))
    print("arm seed noise repeat split")
    for r in runs:
        print(f"{r.arm} {r.seed} {r.noise} {r.repeat} {r.split or '-'}")
    if args.experiment_cmd == "plan":
        for line in _plan_power_lines(args, spec, runs):
            print(line)
    return EXIT_OK


def _experiment_new(args, client) -> int:
    from .experiment_new import run as new_run
    from .experiments.drive import run_experiment

    def start(path: Path) -> int:
        # The same call `maef experiment run PATH --yes` makes: the estimate was just shown and "Run it now?" answered.
        return run_experiment(client or MaefClient(HttpTransport()), path, yes=True, history=_history_lookup())

    return new_run(args, run_fn=start, history=_history_lookup())


def _split_counts(spec, runs, *, as_dict: bool = False):
    """Planned runs per split, and seeds per split: `dev 12 runs/3 seeds, ...`."""
    from .experiments import splits as split_rules

    runs_by = split_rules.counts(r.split for r in runs)
    seeds_by = split_rules.counts(spl for _seed, spl in sorted({(r.seed, r.split) for r in runs}))
    if as_dict:
        return {n: {"runs": runs_by[n], "seeds": seeds_by[n]} for n in runs_by}
    return ", ".join(f"{n} {runs_by[n]} runs/{seeds_by[n]} seeds" for n in runs_by) or "none"


def _factorial_json(spec) -> dict:
    info = spec.fraction_info()
    return {
        "design": "factorial",
        "factors": {f: list(levels) for f, levels in (spec.factors or {}).items()},
        "cells": spec.factorial_cells(),
        "fraction": info.to_dict() if info is not None else None,
    }


def _factorial_text(spec) -> str:
    lines = ["design: factorial"]
    lines += [f"  factor {f}: {', '.join(levels)}" for f, levels in (spec.factors or {}).items()]
    info = spec.fraction_info()
    lines.append(info.render() if info is not None else "full factorial: every combination of levels")
    return "\n".join(lines)


def _open_ledger():
    """The project's local ledger (MAEF_DB, else runs/maef.db), or None when there is no ledger yet: no ledger
    is ever created. Opening an existing one migrates it forward, like every other command that opens it."""
    from .ledger import Ledger

    target = os.environ.get("MAEF_DB") or str(project_root() / "runs" / "maef.db")
    if not target.startswith(("postgres://", "postgresql://")) and not Path(target).is_file():
        return None
    try:
        return Ledger.open(target)
    except Exception:  # noqa: BLE001  # an unreadable ledger only costs the command its history
        return None


def _history_lookup():
    """Token history from the project's ledger, or None when there is no ledger yet."""
    ledger = _open_ledger()
    return ledger.token_history if ledger is not None else None


def _experiment_power(args) -> int:
    from .experiments import power

    if args.effect <= 0 or not 0 < args.alpha < 1 or not 0 < args.power < 1:
        _err("--effect must be positive; --alpha and --power between 0 and 1")
        return EXIT_USAGE
    ledger = _open_ledger()
    if ledger is None:
        _err("no ledger: there is no runs/maef.db (or MAEF_DB) to read a pilot from")
        return EXIT_FAILURE
    try:
        observations, cost = power.pilot(ledger, args.experiment, [args.metric])
    except Exception as exc:  # noqa: BLE001  # an unknown experiment or an unreadable ledger is a plain error
        _err(f"error: {exc}")
        return EXIT_FAILURE
    rows = observations[args.metric]
    if not rows:
        _err(f"no scored runs for metric {args.metric!r} in experiment {args.experiment}")
        return EXIT_FAILURE
    components = power.variance_components(rows, cost_per_run=cost)
    if components.within is None:
        _err("no repeats: at least two repeats per instance are needed to estimate the within-instance variance")
        return EXIT_FAILURE
    result = power.plan(components, args.effect, args.alpha, args.power)
    if args.json:
        print(json.dumps({"experiment": args.experiment, "metric": args.metric, **result}, indent=2))
    else:
        print(power.render(result, args.metric))
    return EXIT_OK


def _plan_power_lines(args, spec, runs) -> list[str]:
    """The MDE of the spec's size, per metric, from a pilot in the ledger; or why there is no variance data."""
    from .experiments import power

    instances = len({(r.seed, r.noise) for r in runs})
    repeats = len(runs) / instances if instances else 0
    if args.power_from is None:
        return ["power: no variance data (pass --power-from EXPERIMENT after a pilot)"]
    ledger = _open_ledger()
    if ledger is None:
        return [f"power: no variance data: no ledger to read experiment {args.power_from} from"]
    try:
        observations, cost = power.pilot(ledger, args.power_from, spec.metrics)
    except Exception as exc:  # noqa: BLE001
        return [f"power: no variance data ({exc})"]
    lines = []
    for metric in spec.metrics:
        components = power.variance_components(observations[metric], cost_per_run=cost)
        mde = power.minimum_detectable_effect(components, instances, repeats)
        if mde is None:
            lines.append(f"power: {metric}: no variance data")
        else:
            lines.append(
                f"power: {metric}: minimum detectable effect {mde:.3f} at {instances} instances x "
                f"{repeats:.1f} repeats (power 0.8)"
            )
    return lines


def _experiment_estimate(args, spec, arms) -> int:
    from .experiments import project_definitions
    from .experiments.cost import estimate, render

    definitions = project_definitions(project_root())
    profiles = {
        a.name: definitions.resolve(a.agent_ref, revision=a.revision, overrides=spec.arms[a.name].overrides).profile
        for a in arms
    }
    result = estimate(spec, arms, profiles, _history_lookup())
    if args.json:
        value = result.to_dict()
        if spec.design == "factorial":
            value["design"] = _factorial_json(spec)
        print(json.dumps(value, indent=2))
    else:
        if spec.design == "factorial":
            print(_factorial_text(spec))
        print(render(result))
    return EXIT_OK


def _money(value: float | None) -> str:
    return "unknown" if value is None else f"${value:,.4f}"


def _iso_day(text: str) -> str:
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date (YYYY-MM-DD)") from None


def _search_args(s: argparse.ArgumentParser) -> None:
    """The filters `experiment list` and `runs search` share (see search.py for their semantics)."""
    s.add_argument("--agent", metavar="ID[@VARIANT]", help="base agent id (any variant) or agent@variant exactly")
    s.add_argument("--model", metavar="ID", help="model profile id, or a served model id the provider reported")
    s.add_argument("--family", metavar="NAME", help="task family")
    s.add_argument("--metric", metavar="NAME", help="experiments listing it; runs with a score for it")
    s.add_argument("--since", metavar="YYYY-MM-DD", type=_iso_day, help="created on or after this UTC day")
    s.add_argument("--until", metavar="YYYY-MM-DD", type=_iso_day, help="created on or before this UTC day")
    s.add_argument("--limit", type=int, metavar="N", help="at most N results (default: all)")
    s.add_argument("--offset", type=int, default=0, metavar="N", help="skip the first N results")


def _search_filters(args) -> dict:
    return {
        k: v
        for k in ("agent", "model", "family", "metric", "since", "until", "arm", "ending", "experiment", "limit")
        if (v := getattr(args, k, None)) is not None
    } | ({"offset": args.offset} if getattr(args, "offset", 0) else {})


def _table(rows: list[list[str]]) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(cell.ljust(w) for cell, w in zip(r, widths, strict=True)).rstrip() for r in rows)


def metrics_markdown() -> str:
    """The metric reference table of docs/BENCHMARKS.md: the latest version of each metric."""
    from .scoring import list_metrics

    direction = {True: "higher", False: "lower", None: "-"}
    lines = ["| name | version | group | unit | better | description |", "| --- | --- | --- | --- | --- | --- |"]
    for m in (d.describe() for d in list_metrics()):
        text = m["description"].replace("|", "\\|")
        better = direction[m["higher_is_better"]]
        lines.append(f"| `{m['name']}` | {m['version']} | {m['group']} | {m['unit']} | {better} | {text} |")
    return "\n".join(lines)


def _metrics_list(args) -> int:
    from .scoring import list_metrics

    if args.markdown:
        print(metrics_markdown())
        return EXIT_OK
    defs = [m.describe() for m in list_metrics()]
    direction = {True: "higher", False: "lower", None: "-"}
    rows = [["name", "version", "group", "unit", "better", "description"]]
    rows += [
        [m["name"], str(m["version"]), m["group"], m["unit"], direction[m["higher_is_better"]], m["description"]]
        for m in defs
    ]
    _out(args, defs, _table(rows))
    return EXIT_OK


def _metrics_rescore(client: MaefClient, args) -> int:
    result = client.rescore(run_id=args.run, experiment_id=args.experiment, metrics=args.metric)
    print(
        f"rescored {result['runs']} run(s): {result['rows_written']} score row(s) written, "
        f"{len(result['errors'])} error(s)"
    )
    for e in result["errors"]:
        _err(f"  {e['run_id']} {e['metric']}@{e['version']}: {e['error']}")
    return EXIT_FAILURE if result["errors"] else EXIT_OK


def _experiment_status_text(d: dict) -> str:
    p, s = d["progress"], d["spend"]
    lines = [
        f"experiment: {d['id']}",
        f"status: {d['status']}" + (f" ({d['stop_reason']})" if d.get("stop_reason") else ""),
        f"progress: {p['done']}/{p['total']} done",
    ]
    rows = [["arm", "done", "in flight", "queued", "lost", "abandoned"]]
    rows += [
        [arm, *(str(a[k]) for k in ("done", "in_flight", "queued", "lost", "abandoned"))]
        for arm, a in p["by_arm"].items()
    ]
    lines.append(_table(rows))
    ceiling = f" of ceiling {_money(s['ceiling_usd'])}" if s.get("ceiling_usd") is not None else " (no ceiling)"
    lines.append(f"spend: {_money(s['spent_usd'])}{ceiling}; reserved in flight {_money(s['reserved_usd'])}")
    eta = d.get("eta_seconds")
    lines.append("eta: " + ("unknown (nothing has finished)" if eta is None else f"about {eta:.0f}s"))
    uses, unack = d.get("test_split_uses", 0), d.get("test_split_unacknowledged", 0)
    lines.append(f"test split used {uses} times ({unack} unacknowledged)")
    return "\n".join(lines)


def _experiment_attribute(client: MaefClient, args) -> int:
    """The model is fitted here, from the server's long table: statsmodels is needed by the client only."""
    from .experiments import attribution

    try:
        attribution.require_statsmodels()
        table = attribution.AttributionTable.model_validate(client.experiment_attribution_table(args.id, args.metric))
        report = attribution.fit(table)
    except attribution.AttributionError as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    if args.format == "json":
        print(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    else:
        print(attribution.render_text(report))
    return EXIT_OK


def _experiment_remote(client: MaefClient, args) -> int:
    """The experiment commands that talk to the API."""
    cmd = args.experiment_cmd
    if cmd == "run":
        from .experiments.drive import run_experiment

        if (args.spec is None) == (args.resume is None):
            _err("give either a spec file or --resume ID")
            return EXIT_USAGE
        if args.concurrency < 1 or args.max_attempts < 1:
            _err("--concurrency and --max-attempts must be at least 1")
            return EXIT_USAGE
        if args.use_test_split != bool((args.reason or "").strip()):
            _err('--use-test-split and --reason "<text>" go together')
            return EXIT_USAGE
        return run_experiment(
            client,
            args.spec,
            test_split_why=args.reason.strip() if args.use_test_split else None,
            resume=args.resume,
            yes=args.yes,
            concurrency=args.concurrency,
            timeout=args.timeout,
            do_grade=not args.no_grade,
            max_attempts=args.max_attempts,
            history=_history_lookup(),
            no_lock=args.no_lock,
        )
    if cmd == "stop":
        record = client.experiment_stop(args.id, args.reason)
        print(f"{record['id']}: {record['status']}" + (f" ({record['stop_reason']})" if record["stop_reason"] else ""))
    elif cmd == "status":
        detail = client.experiment_get(args.id)
        detail.pop("slots", None)
        _out(args, detail, _experiment_status_text(detail))
    elif cmd == "report":
        if args.format == "json":
            print(json.dumps(client.experiment_report(args.id), indent=2, ensure_ascii=False))
        else:
            print(client.experiment_report_markdown(args.id), end="")
    elif cmd == "attribute":
        return _experiment_attribute(client, args)
    elif cmd == "results":
        return _experiment_results(client, args)
    elif cmd == "export":
        return _experiment_export(client, args)
    elif cmd == "list":
        records = client.experiment_list(**_search_filters(args))
        _out(args, records, "\n".join(_experiment_line(r) for r in records))
    return EXIT_OK


def _headline_text(headline: dict | None) -> str:
    if not headline:
        return ""
    diff = headline.get("diff")
    value = "" if diff is None else f" {diff:+.3g}"
    return f"{headline['metric']}{value} ({headline['arm']} vs {headline['baseline']}, {headline['verdict']})"


def _experiment_line(r: dict) -> str:
    return "\t".join(
        (
            r["id"],
            r["status"],
            r["created_at"],
            f"arms={r['arm_count']}",
            f"runs={r['run_count']}",
            _headline_text(r.get("headline")),
            r["question"],
        )
    )


def _experiment_results(client: MaefClient, args) -> int:
    """The runs of an experiment as a table on stdout or in a file (parquet only in a file, and needs pyarrow)."""
    from .experiments import results

    table = client.experiment_results(args.id)
    out = Path(args.output) if args.output else None
    if args.format == "parquet":
        if out is None:
            _err("error: --format parquet writes a binary file: give -o FILE")
            return EXIT_USAGE
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            _err("error: parquet needs pyarrow; install with: uv pip install 'maef-control-plane[analysis]'")
            return EXIT_USAGE
        out.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(
            pa.Table.from_pylist(table["rows"]) if table["rows"] else pa.table({c: [] for c in table["columns"]}), out
        )
        _err(f"wrote {out}")
        return EXIT_OK
    text = results.render(table, args.format)
    if out is None:
        print(text, end="")
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        _err(f"wrote {out}")
    return EXIT_OK


def _experiment_export(client: MaefClient, args) -> int:
    """Write the export bundle: a `.tar.gz` file as the server built it, or its contents unpacked into a new or
    empty folder. A refusal that is about the request (never run, still running) exits 2."""
    import io
    import tarfile

    out = Path(args.output)
    as_file = out.name.endswith((".tar.gz", ".tgz"))
    if not as_file and out.exists() and (not out.is_dir() or any(out.iterdir())):
        _err(f"error: {out} exists and is not an empty folder")
        return EXIT_USAGE
    try:
        data = client.experiment_export(
            args.id,
            allow_running=args.allow_running,
            redact=args.redact,
            author_name=args.author_name,
            author_orcid=args.author_orcid,
            author_affiliation=args.author_affiliation,
            license=args.license,
        )
    except MaefClientError as exc:
        if exc.code in ("experiment_not_run", "experiment_running", "export_bad_author", "export_bad_license"):
            _err(f"error: {exc}")
            return EXIT_USAGE
        raise
    if as_file:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
    else:
        out.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                member.name = member.name.partition("/")[2]  # drop the bundle's top folder
            tar.extractall(
                out, members=[m for m in tar.getmembers() if m.name], filter="data"
            )  # our own bytes, "data" filter
    _err(f"wrote {out}")
    return EXIT_OK


def _registry(args) -> int:
    from .oci import OciError, RegistryClient, parse_reference, pull, push_agent, push_component
    from .signing import SigningError

    try:
        reference = parse_reference(args.target if args.cmd == "push" else args.reference)
        client = RegistryClient(reference.registry, plain_http=True if args.plain_http else None)
        if args.cmd == "push":
            path = Path(args.path)
            is_agent = (path / "agent.yaml").is_file() if path.is_dir() else path.name == "agent.yaml"
            pushed = (
                push_agent(path, reference, client=client)
                if is_agent
                else push_component(path, reference, client=client)
            )
            for component in pushed.components:
                for line in component.lines():
                    _err(line)
            for line in pushed.lines():
                _err(line)
            if args.sign:
                _sign(reference, pushed, Path(args.key or "cosign.key"))
            return EXIT_OK
        root = Path(args.root) if args.root else None
        _require_signature(reference, client, root)
        result = pull(
            reference,
            dest=Path(args.dest) if args.dest else None,
            project=root,
            cache=Path(args.cache) if args.cache else None,
            client=client,
        )
    except (OciError, SigningError) as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    _err(f"pulled {result.kind}/{result.name}@{result.version} ({result.digest}) into {result.dest}")
    for component in result.components:
        _err(f"  component {component}")
    return EXIT_OK


def _sign(reference, pushed, key: Path) -> None:
    """Sign the pushed manifest and attach SLSA provenance (cosign). An error is reported; the push stands."""
    from datetime import UTC, datetime

    from . import oci, signing

    try:
        signing.sign(reference, pushed.manifest_digest, key)
        source = oci.source_annotations(Path.cwd())
        components = [
            {"kind": "component", "name": str(c.reference), "digest": c.digest} for c in pushed.components
        ] or [{"kind": "artifact", "name": str(reference), "digest": pushed.digest}]
        statement = signing.provenance(
            reference,
            pushed.manifest_digest,
            source_commit=source.get(oci.ANNOTATION_REVISION),
            source_url=source.get(oci.ANNOTATION_SOURCE),
            builder_version=_version(),
            components=components,
            created=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        signing.attest(reference, pushed.manifest_digest, statement, key)
    except signing.SigningError as exc:
        _err(f"error: {exc}")
        return
    _err(f"signed {reference} ({pushed.manifest_digest}) with provenance")


def _require_signature(reference, client, root: Path | None) -> None:
    """The [registry] policy of the project: refuse an unsigned artifact before anything is written."""
    from . import signing

    try:
        project = root or project_root()
    except ProjectNotFoundError:
        return
    if not signing.policy(project).require_signed:
        return
    digest = signing.manifest_digest(client, reference)
    signing.require(reference, digest, project)


def _plugin(args) -> int:
    from .components import ComponentError, import_plugin

    maps = {}
    for item in args.map:
        server, _, target = item.partition("=")
        if not server or not target:
            _err(f"error: --map wants SERVER=ID@VERSION, got {item!r}")
            return EXIT_USAGE
        maps[server] = target
    try:
        root = Path(args.root) if args.root else project_root()
        result = import_plugin(
            Path(args.path), root, name=args.name, version=args.version, maps=maps, dry_run=args.dry_run
        )
    except ComponentError as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    for line in result.converted:
        print(f"converted      {line}")
    for line in result.not_converted:
        _err(f"not converted  {line}")
    where = f" into {result.dest}" if result.dest else ""
    _err(f"{'would import' if args.dry_run else 'imported'} plugin/{result.name}@{result.version}{where}")
    return EXIT_OK


def _alias(args) -> int:
    from .aliases import AliasError, history, load_report, move, read_alias
    from .oci import OciError, RegistryClient, parse_reference

    try:
        if args.alias_cmd == "history":
            ledger = _open_ledger()
            if ledger is None:
                _err("error: no ledger yet (run something first)")
                return EXIT_FAILURE
            rows = history(ledger, args.agent, args.alias)
            if not rows:
                _err(f"no moves of {args.agent}@{args.alias}")
            for row in rows:
                forced = f" forced: {row['reason']}" if row.get("forced") else ""
                print(
                    f"{row.get('ts', '')} {row.get('from_digest') or 'unset'} -> {row.get('to_digest')} "
                    f"evidence={row.get('experiment_id')} report={row.get('report_digest')} "
                    f"verdict={row.get('verdict')} by {row.get('actor') or '?'}{forced}"
                )
            return EXIT_OK
        if args.alias_cmd == "show":
            client = RegistryClient(args.repo.split("/")[0], plain_http=True if args.plain_http else None)
            digest = read_alias(client, args.repo.split("/", 1)[1], args.alias)
            print(digest or "unset")
            return EXIT_OK
        if args.to.startswith("sha256:"):
            if not args.repo:
                raise AliasError("a bare digest needs --repo")
            target = parse_reference(f"{args.repo}@{args.to}")
        else:
            target = parse_reference(args.to)
        if not target.tag and not target.digest:
            raise AliasError("--to needs a tag or a digest")
        ledger = _open_ledger()
        if ledger is None:
            raise AliasError("no ledger yet: an alias move needs the experiment record it cites")
        from .artifacts import default_artifact_store

        report, report_digest = load_report(ledger, default_artifact_store(), args.evidence)
        client = RegistryClient(target.registry, plain_http=True if args.plain_http else None)
        moved = move(
            agent=args.agent,
            alias=args.alias,
            target=target,
            experiment_id=args.evidence,
            report=report,
            report_digest=report_digest,
            client=client,
            ledger=ledger,
            arm=args.arm,
            force=args.force,
            reason=args.reason,
            actor=args.actor or os.environ.get("USER") or "",
        )
    except (AliasError, OciError) as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    _err(
        f"@{moved.alias} {moved.from_digest or 'unset'} -> {moved.to_digest} "
        f"(evidence {moved.experiment_id}, {moved.verdict})"
    )
    return EXIT_OK


def _component(args) -> int:
    from .components import find_component_dirs, inspect_component

    path = Path(args.path)
    if args.component_cmd == "digest":
        found, problems = inspect_component(path)
        if found is None or problems:
            for problem in problems:
                _err(f"{args.path}: {problem}")
            return EXIT_FAILURE
        print(found.digest)
        return EXIT_OK
    _found, problems = inspect_component(path)
    try:
        root = Path(args.root) if args.root else project_root()
    except ProjectNotFoundError:
        root = None
    if root is not None and path.is_dir() and _found is not None and not problems:
        index_dirs = [d for d in find_component_dirs(root.resolve()) if d.resolve() != path.resolve()]
        for other in index_dirs:
            peer, peer_problems = inspect_component(other)
            if (
                peer is not None
                and not peer_problems
                and (peer.kind, peer.name, peer.version) == (_found.kind, _found.name, _found.version)
                and peer.digest != _found.digest
            ):
                problems.append(
                    f"{_found.kind}/{_found.name}@{_found.version} also exists with different content at "
                    f"{other}: a version is immutable"
                )
    for problem in problems:
        _err(f"{args.path}: {problem}")
    return EXIT_FAILURE if problems else EXIT_OK


def _lock(args) -> int:
    from . import lockfile
    from .experiments import project_definitions

    root = project_root()
    definitions = project_definitions(root)
    if args.check:
        if args.upgrade is not None:
            _err("--check and --upgrade do not go together")
            return EXIT_USAGE
        problems = lockfile.check_lock(definitions)
        for problem in problems:
            _err(f"stale: {problem}")
        if problems:
            _err("run `maef lock` to update maef.lock")
        return EXIT_FAILURE if problems else EXIT_OK
    try:
        old = lockfile.read_lock(root)
    except lockfile.LockError as exc:
        _err(f"error: {exc.message}")
        return EXIT_FAILURE
    try:
        new, changes, warnings = lockfile.compute_lock(
            definitions,
            old,
            upgrade=args.upgrade is not None,
            only=frozenset(args.upgrade or ()),
        )
    except lockfile.LockingError as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    for change in changes:
        print(change.render())
    for warning in warnings:
        _err(f"warning: {warning}")
    wrote = lockfile.write_lock(root, new)
    _err(
        f"{'wrote' if wrote else 'unchanged:'} {lockfile.LOCK_FILE}"
        + (f" ({len(new.agents)} entries)" if wrote else "")
    )
    return EXIT_OK


def _plan(args) -> int:
    from .experiments import project_definitions
    from .oci import OciError, RegistryClient
    from .plan import PlanError, build_plan, save_plan

    root = project_root()
    definitions = project_definitions(root)
    client = (
        RegistryClient(args.repo.split("/")[0], plain_http=True if args.plain_http else None) if args.repo else None
    )
    try:
        plan = build_plan(definitions, _open_ledger(), registry=args.repo, client=client)
    except (PlanError, OciError) as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    for line in plan.render():
        print(line)
    if args.out:
        save_plan(plan, Path(args.out))
        _err(f"wrote {args.out}")
    if plan.conflicts:
        return EXIT_FAILURE
    return 2 if args.detailed_exitcode and plan.changes else EXIT_OK


def _apply(args) -> int:
    from . import lockfile
    from .experiments import project_definitions
    from .oci import OciError, RegistryClient
    from .plan import PlanError, apply_plan, load_plan

    ledger = _open_ledger()
    if ledger is None:
        _err("error: no ledger yet: apply records the state there")
        return EXIT_FAILURE
    try:
        plan = load_plan(Path(args.plan))
        client = (
            RegistryClient(plan.registry.split("/")[0], plain_http=True if args.plain_http else None)
            if plan.registry
            else None
        )
        lines = apply_plan(plan, project_definitions(project_root()), ledger, client=client)
    except (PlanError, OciError, lockfile.LockError, lockfile.LockingError) as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    for line in lines:
        _err(line)
    return EXIT_OK


def _state(args) -> int:
    from .plan import PlanError, show_state

    ledger = _open_ledger()
    if ledger is None:
        _err("error: no ledger yet")
        return EXIT_FAILURE
    if args.state_cmd == "list":
        rows = ledger.artifact_state()
        if not rows:
            _err("nothing recorded")
        for row in rows:
            print(f"{row['address']} {row['version']} {row['digest'][:19]}... {row['reference']}")
        return EXIT_OK
    try:
        for line in show_state(args.address, ledger):
            print(line)
    except PlanError as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    return EXIT_OK


def _schema_export(args) -> int:
    from .schemas import check_schemas, default_check_dir, schemas_dir, write_schemas

    directory = Path(args.dir) if args.dir else (default_check_dir() if args.check else schemas_dir())
    if args.check:
        drift = check_schemas(directory)
        for name in drift:
            _err(f"{directory / (name + '.schema.json')}: out of date; run `maef schema export`")
        return EXIT_FAILURE if drift else EXIT_OK
    for path in write_schemas(directory):
        print(f"wrote {path}")
    return EXIT_OK


def _draft(client: MaefClient, args) -> int:
    cmd = args.draft_cmd
    if cmd == "new":
        if bool(args.agent) == bool(args.new_agent):
            _err("give AGENT or --new-agent ID")
            return EXIT_USAGE
        draft = client.draft_create(args.agent, args.new_agent)
        _out(args, draft, f"{draft['id']} {draft['branch']}")
    elif cmd == "write":
        content = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        client.draft_write(args.draft_id, args.path, content)
        _err(f"wrote {args.path}")
    elif cmd == "review":
        review = client.draft_review(args.draft_id)
        if args.json:
            print(json.dumps(review, indent=2))
        else:
            print(review["diff"] or "(no changes)")
            print(_permission_summary(review["permissions"]))
            for f in review["findings"]:
                print(f"{f['path']}: {'warning: ' if f['severity'] == 'warning' else ''}{f['message']}")
            print("publishable" if review["publishable"] else "NOT publishable: fix lint errors")
    elif cmd == "publish":
        out = client.draft_publish(args.draft_id, args.message)
        _out(args, out, out["revision"])
    elif cmd == "discard":
        client.draft_discard(args.draft_id)
    elif cmd == "list":
        drafts = client.draft_list()
        _out(
            args,
            drafts,
            "\n".join(f"{d['id']}\t{d['agent_id']}\t{d['branch']}\t{d.get('published') or '-'}" for d in drafts),
        )
    return EXIT_OK


def _permission_summary(p: dict) -> str:
    lines = ["permission changes:" if _has_changes(p) else "permission changes: none"]
    if p["new_agent"]:
        lines.append("  new agent")
    for label, key in (
        ("tools added", "tools_added"),
        ("tools removed", "tools_removed"),
        ("mcp servers added", "mcp_servers_added"),
        ("mcp servers removed", "mcp_servers_removed"),
        ("mcp servers with open network added", "mcp_network_open_added"),
    ):
        if p[key]:
            lines.append(f"  {label}: {', '.join(p[key])}")
    if p["network_open"]:
        lines.append(f"  permissions.network_open: {p['network_open']['before']} -> {p['network_open']['after']}")
    for c in p["budget_increases"] + p["runtime_changes"]:
        lines.append(f"  {c['field']}: {c['before']} -> {c['after']}")
    for ref, names in p["mcp_new_secrets"].items():
        lines.append(f"  new secrets for {ref}: {', '.join(names)}")
    return "\n".join(lines)


def _has_changes(p: dict) -> bool:
    return p["new_agent"] or any(
        p[k]
        for k in (
            "tools_added",
            "tools_removed",
            "mcp_servers_added",
            "mcp_servers_removed",
            "network_open",
            "budget_increases",
            "runtime_changes",
            "mcp_new_secrets",
            "mcp_network_open_added",
        )
    )


def _serve_api(args) -> int:
    import uvicorn

    from .auth import AuthError, check_bind

    try:
        check_bind(args.host, tls=bool(args.ssl_certfile))
    except AuthError as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    project_root()  # fail with a clear message before the app imports
    uvicorn.run(
        "maef_api.main:app",
        host=args.host,
        port=args.port,
        ssl_certfile=args.ssl_certfile,
        ssl_keyfile=args.ssl_keyfile,
    )
    return EXIT_OK


def _next_steps(checkout: bool) -> str:
    """The same commands README and MANUAL show: `make api` / `make worker` in a source checkout (with
    `uv run` for the CLI), the installed `maef` commands in a project made by `maef init`."""
    cli = "uv run maef" if checkout else "maef"
    api = "MAEF_EXECUTION_ENABLED=1 MAEF_ALLOW_DIRTY=1 make api" if checkout else "MAEF_EXECUTION_ENABLED=1 maef api"
    worker = "make worker" if checkout else "maef worker"
    return (
        "next:\n"
        f"  export MAEF_API_TOKEN=$({cli} admin token create --name me --scopes read,runs:write,experiments:write)\n"
        f"  export MAEF_WORKER_CREDENTIAL=$({cli} admin worker create --id worker-1)\n"
        f"  {api}   # terminal 1\n  {worker}   # terminal 2 (same exports)\n"
        f'  {cli} run hello "What time is it?" --wait\n'
        f"  {cli} doctor   # if something does not work"
    )


def _init(args) -> int:
    """Local only: never contacts a server or cloud account."""
    from .localsetup import InitError, init_local, scaffold_project, scaffold_target

    try:
        target = scaffold_target()  # None in a source checkout or inside an existing project
        scaffold = scaffold_project(target) if target is not None else None
        report = init_local(args.backend, args.model_id, args.base_url, args.force, root=target)
    except (InitError, ValueError) as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    if scaffold is not None:
        report["project"] = scaffold
    if args.json:
        print(json.dumps(report, indent=2))
        return EXIT_OK
    prof = report["profile"]
    if scaffold is not None:
        git = {
            "initialised": "git repository created and the starter files committed",
            "existing": "already inside a git repository: commit the starter files before running agents",
        }[scaffold["git"]]
        print(f"project        {scaffold['root']} ({len(scaffold['copied'])} starter files; {git})")
    print(f"model profile  {prof['path']} ({prof['action']})")
    print(f"artifacts      {report['artifacts']}")
    print(f"ledger         {report['ledger']}")
    runtime = report["oci_runtime"]
    print(
        f"oci runtime    found {runtime} (not tested: run `maef doctor --containers`)"
        if runtime
        else "oci runtime    none found (agents that need a container cannot run; `hello` needs none)"
    )
    for w in report["warnings"]:
        _err(f"warning: {w}")
    print(_next_steps(checkout=scaffold is None and source_checkout() is not None))
    return EXIT_OK


def _admin(args) -> int:
    """Talks to the ledger DB directly (not over HTTP): this is the root of trust. Prints a token only at creation."""
    from .auth import (
        AuthError,
        issue_api_token,
        issue_worker_credential,
        local_ledger,
        parse_scopes,
        parse_ttl,
    )

    ledger = local_ledger()
    who, kind, action = "local-cli", args.admin_cmd, args.action
    try:
        if kind == "account":
            from .ledger import AdmissionError

            try:
                cleared = ledger.reset_account(args.id, force=args.force, principal=who)
            except AdmissionError as exc:
                _err(f"error: {exc}")
                return EXIT_FAILURE
            _err(f"reset account {args.id}: cleared {cleared} spent tokens")
        elif kind == "token" and action == "create":
            scopes = parse_scopes(args.scopes)
            ttl = parse_ttl(args.ttl) if args.ttl is not None else None
            token_id, token = issue_api_token(ledger, args.name, scopes, ttl)
            ledger.audit(who, "token.create", f"token:{token_id}", "ok", "local")
            _err(f"created token {token_id} ({args.name}; scopes {','.join(scopes)}); it is shown once")
            print(token)
        elif kind == "token" and action == "list":
            for t in ledger.list_api_tokens():
                print(
                    f"{t['id']}\t{t['name']}\t{','.join(t['scopes'])}\t{t['created_at']}\t"
                    f"{'revoked ' + t['revoked_at'] if t['revoked_at'] else 'active'}\t"
                    f"{'expires ' + t['expires_at'] if t['expires_at'] else 'no expiry'}"
                )
        elif kind == "token":
            ok = ledger.revoke_api_token(args.id)
            ledger.audit(who, "token.revoke", f"token:{args.id}", "ok" if ok else "not_found", "local")
            if not ok:
                _err(f"no active token {args.id}")
                return EXIT_FAILURE
            _err(f"revoked {args.id}")
        elif action == "create":
            token = issue_worker_credential(ledger, args.id)
            ledger.audit(who, "worker.create", f"worker:{args.id}", "ok", "local")
            _err(f"created credential for worker {args.id}; it is shown once")
            print(token)
        elif action == "list":
            for c in ledger.list_worker_credentials():
                print(
                    f"{c['worker_id']}\t{c['created_at']}\t"
                    f"{'revoked ' + c['revoked_at'] if c['revoked_at'] else 'active'}"
                )
        else:
            count = ledger.revoke_worker(args.id)
            ledger.audit(who, "worker.revoke", f"worker:{args.id}", "ok" if count else "not_found", "local")
            if not count:
                _err(f"no active credential for worker {args.id}")
                return EXIT_FAILURE
            _err(f"revoked {count} credential(s) of {args.id}")
    except AuthError as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    return EXIT_OK


def _otel(client: MaefClient, args) -> int:
    from .models import RunDetail

    if not args.endpoint:
        _err("no endpoint: pass --endpoint or set MAEF_OTLP_ENDPOINT")
        return EXIT_USAGE
    try:
        exporter = otel.OtlpHttpExporter(args.endpoint, args.headers_ref, allow_private=args.allow_private)
        if args.run:
            run_ids = [args.run]
        else:
            run_ids = [
                r["id"]
                for r in client.list_runs()
                if r["status"] in TERMINAL_STATUSES and (not args.since or r["created_at"] >= args.since)
            ]
        exported = 0
        for run_id in run_ids:
            run = RunDetail.model_validate(client.get_run(run_id))
            if run.status not in TERMINAL_STATUSES:
                _err(f"skipping {run_id}: still {run.status}")
                continue
            exporter.export(otel.run_to_spans(run))
            exported += 1
    except otel.OtlpExportError as exc:
        _err(f"error: export failed: {exc}")
        return EXIT_FAILURE
    _out(args, {"exported": exported}, f"exported {exported} run(s)")
    return EXIT_OK


def _eval(client: MaefClient, args) -> int:
    path = Path(args.suite)
    if not path.is_file():
        path = project_root() / "evals" / f"{args.suite}.yaml"
        if not path.is_file():
            path = bundled_dir() / "evals" / f"{args.suite}.yaml"
    try:
        suite = evals.load_suite(path)
    except (OSError, ValueError) as exc:
        _err(f"error: cannot load suite {args.suite}: {str(exc).splitlines()[0] if str(exc) else type(exc).__name__}")
        return EXIT_FAILURE
    results = []
    for revision in args.revision or [None]:
        _err(f"suite {suite.id} @ {revision or 'working tree'}")
        results.append(
            evals.run_suite(
                client,
                suite,
                revision=revision,
                timeout_seconds=args.timeout,
                on_task=lambda t: _err(
                    f"  {t.task_id}: {'pass' if t.passed else 'FAIL'} ({t.status}, {t.tokens_used} tokens)"
                ),
            )
        )
    comparison = evals.compare(results)
    report = comparison.to_markdown()
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        _err(f"wrote {args.out}")
    if args.json:
        print(
            json.dumps(
                {
                    "comparison": comparison.model_dump(mode="json"),
                    "results": [{**r.model_dump(mode="json"), "pass_rate": r.pass_rate} for r in results],
                }
            )
        )
    else:
        print(report)
    return EXIT_FAILURE if results[-1].failed_tasks else EXIT_OK


def _agent_ref(run: dict) -> str:
    return run["agent_id"] + (f"@{run['variant']}" if run.get("variant") else "")


def _dispatch(client: MaefClient, args) -> int:
    cmd = args.cmd
    if cmd == "agents":
        agents = client.list_agents()
        _out(args, agents, "\n".join(f"{a['id']}\t{a.get('display_name', '')}" for a in agents))
    elif cmd in ("preview", "run"):
        return _run(client, args)
    elif cmd == "decide":
        return _decide(client, args)
    elif cmd == "otel":
        return _otel(client, args)
    elif cmd == "eval":
        return _eval(client, args)
    elif cmd == "draft":
        return _draft(client, args)
    elif cmd == "status":
        run = client.get_run(args.run_id)
        run.pop("events", None)
        _out(
            args,
            run,
            f"{run['id']} {run['status']}" + (f" ({run['terminal_reason']})" if run.get("terminal_reason") else ""),
        )
    elif cmd == "runs":
        found = client.list_runs(**_search_filters(args))
        _out(
            args,
            found,
            "\n".join(
                f"{r['id']}\t{r['status']}\t{r.get('ending') or '-'}\t{_agent_ref(r)}\t{r['created_at']}" for r in found
            ),
        )
    elif cmd == "events":
        if args.follow:
            for event in client.events(args.run_id):
                _print_event(args, event)
        else:
            for event in client.get_run(args.run_id).get("events", []):
                _print_event(args, event)
    elif cmd == "cancel":
        out = client.cancel(args.run_id)
        _out(args, out, out["outcome"])
    elif cmd == "artifacts":
        refs = client.artifacts(args.run_id)
        _out(args, refs, "\n".join(f"{r['digest']}\t{r['size']}\t{r['name']}" for r in refs))
    elif cmd == "get":
        dest = Path(args.output)
        if dest.exists() and not args.force:
            _err(f"{dest} exists; use --force to overwrite")
            return EXIT_FAILURE
        dest.write_bytes(client.download(args.digest))
        _err(f"wrote {dest}")
    elif cmd == "result":
        text = client.result_text(args.run_id)
        if text is None:
            _err("no output.md artifact for this run")
            return EXIT_FAILURE
        _out(args, {"run_id": args.run_id, "result": text}, text)
    return EXIT_OK


def main(argv: list[str] | None = None, client: MaefClient | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE
    try:
        if args.cmd == "lint":
            return _lint(args)
        if args.cmd == "doctor":
            return _doctor(args)
        if args.cmd == "agent":
            if args.agent_cmd == "gate":
                from .gate_cli import run as gate_run

                return gate_run(args, client or MaefClient(HttpTransport()), history=_history_lookup())
            if args.agent_cmd in ("bundle", "install"):
                from .bundle import run_cli as bundle_cli

                return bundle_cli(args, project_root)
            if args.agent_cmd in ("promote", "tag", "info"):
                return _agent_release(args, client)
            return _agent_render(args)
        if args.cmd == "experiment":
            if args.experiment_cmd in ("validate", "plan", "estimate", "power"):
                return _experiment(args)
            if args.experiment_cmd == "new":
                return _experiment_new(args, client)
            return _experiment_remote(client or MaefClient(HttpTransport()), args)
        if args.cmd == "metrics":
            if args.metrics_cmd == "list":
                return _metrics_list(args)
            return _metrics_rescore(client or MaefClient(HttpTransport()), args)
        if args.cmd == "task":
            from .task_cli import run as task_run

            return task_run(args)
        if args.cmd == "component":
            return _component(args)
        if args.cmd in ("push", "pull"):
            return _registry(args)
        if args.cmd == "lock":
            return _lock(args)
        if args.cmd == "plan":
            return _plan(args)
        if args.cmd == "apply":
            return _apply(args)
        if args.cmd == "state":
            return _state(args)
        if args.cmd == "alias":
            return _alias(args)
        if args.cmd == "plugin":
            return _plugin(args)
        if args.cmd == "schema":
            return _schema_export(args)
        if args.cmd == "admin":
            return _admin(args)
        if args.cmd == "demo":
            from .demo import run_demo

            return run_demo(seeds=args.seeds, repeats=args.repeats, keep=args.keep, as_json=args.json)
        if args.cmd == "init":
            return _init(args)
        if args.cmd == "bench":
            return _bench(lambda: client or MaefClient(HttpTransport()), args)
        if args.cmd == "api":
            return _serve_api(args)
        if args.cmd == "worker":
            from .worker import main as worker_main

            return worker_main()
        if args.cmd == "mcp":
            from .gateway import Gateway

            return Gateway(client or MaefClient(HttpTransport()), sys.stdin.buffer, sys.stdout.buffer).serve()
        return _dispatch(client or MaefClient(HttpTransport()), args)
    except (MaefClientError, ProjectNotFoundError) as exc:
        _err(f"error: {exc}")
        return EXIT_FAILURE
    except OSError as exc:
        _err(f"error: {exc.strerror or exc}")
        return EXIT_FAILURE
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
