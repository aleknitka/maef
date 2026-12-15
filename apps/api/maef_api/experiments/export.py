"""`maef experiment export`: a self-contained, deterministic bundle of an experiment in open formats.

The bundle holds only JSON, JSONL, CSV, YAML and Markdown, plus run artifacts as their original bytes; a reader
needs no MAEF. Layout (relative to the bundle root):

    README.md  spec.yaml  experiment.json  scores.csv  report.md  report.json  SHA256SUMS
    ro-crate-metadata.json  CITATION.cff   (RO-Crate 1.1 + PROV, see crate.py)
    definitions/<definition digest>/{agent.yaml, definition.json, overlay.json?, files/..., mcp/<id>.yaml}
    profiles/models/<id>.yaml   profiles/sandboxes/<id>.yaml
    runs/<run id>/{manifest.json, events.jsonl, transcript.jsonl?, artifacts.json, artifacts/<NN>-<name>}

Deterministic: the same stored data always gives the same bytes. No export timestamp (a generated report is dated
by the experiment's own last run end), sorted keys, stable ordering, and a tarball with sorted entries, mtime 0,
uid/gid 0 and a gzip header without a time or a file name.

Secrets: the values of the secrets the exporting process can see (the environment variables the pinned profiles and
MCP manifests reference by `env:NAME`, and any variable whose name says key, token, secret or password) are
looked for in every file. A bundle that would contain one is refused (409 `export_contains_secret`, naming the
files, never the value) unless `redact` is set: then each occurrence becomes `[REDACTED]`, the README lists the
files, and the checksums are computed after redaction.
"""

import csv
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
from collections.abc import Mapping
from importlib import metadata

import yaml

from ..artifacts import ArtifactError
from ..ledger import Ledger
from ..manifest import ARTIFACT_NAME as MANIFEST_ARTIFACT
from ..manifest import DISTRIBUTION
from . import crate, service
from . import report as report_service
from . import results as results_service
from .service import ExperimentError

REDACTED = b"[REDACTED]"
TRANSCRIPT_NAME = "transcript.jsonl"
MIN_SECRET_CHARS = 8  # shorter values are not treated as secrets: they would match ordinary text
_SECRET_NAME = re.compile(r"(^|_)(API_?KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?)($|_)")
_ENV_REF = re.compile(rb"env:([A-Z][A-Z0-9_]{1,63})")
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@=+,-]*$")
SCORE_COLUMNS = (
    "experiment",
    "arm",
    "seed",
    "noise",
    "repeat",
    "split",
    "attempt",
    "run_id",
    "ending",
    "metric",
    "value",
)


def _json(value) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def _jsonl(rows) -> bytes:
    return "".join(
        json.dumps(r, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n" for r in rows
    ).encode()


def _yaml(value) -> bytes:
    return yaml.safe_dump(value, sort_keys=True, allow_unicode=True, default_flow_style=False).encode()


def _segment(name: str) -> str:
    """A path segment taken from stored data; anything that could leave its folder is refused."""
    if not _SAFE_SEGMENT.match(name) or ".." in name:
        raise ExperimentError(409, "export_unsafe_name", "A stored name is not safe as a file name in a bundle.")
    return name


def _file_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".") or "artifact"


def _relpath(path: str) -> str:
    parts = path.split("/")
    if path.startswith("/") or any(p in ("", ".", "..") for p in parts) or "\\" in path:
        raise ExperimentError(409, "export_unsafe_name", "A pinned file path is not safe in a bundle.")
    return path


def _maef_version() -> str:
    try:
        return metadata.version(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return "unknown"


# --- collecting ---


def _report_files(ledger: Ledger, artifacts, runs, record, facts: list[dict]) -> dict[str, bytes]:
    """The stored report, or one built now (not stored) and dated by the experiment's last run end."""
    stored: dict[str, bytes] = {}
    for fmt in ("json", "md"):
        last = ledger.latest_experiment_report(record.id, fmt)
        if last is None:
            break
        try:
            stored[fmt] = artifacts.read(last["digest"])
        except ArtifactError:
            break
    if len(stored) == 2:
        return {"report.json": stored["json"], "report.md": stored["md"]}
    ends = [f["finished_at"] for f in facts if f["finished_at"]]
    report = report_service.build_report(
        ledger, artifacts, record.id, runs=runs, generated_at=max(ends) if ends else record.created_at
    )
    return {
        "report.json": report_service.to_json(report).encode(),
        "report.md": report_service.render_markdown(report).encode(),
    }


def _collect_definitions(pinned_by_digest: dict) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    models: dict[str, dict[str, bytes]] = {}
    sandboxes: dict[str, dict[str, bytes]] = {}

    def keep(bucket: dict[str, dict[str, bytes]], profile) -> str:
        data = _yaml(profile.model_dump(mode="json"))
        bucket.setdefault(_segment(profile.id), {})[hashlib.sha256(data).hexdigest()] = data
        return hashlib.sha256(data).hexdigest()

    def where(bucket_name: str, bucket: dict, pid: str, content_digest: str) -> str:
        multiple = len(bucket[pid]) > 1
        return f"profiles/{bucket_name}/{pid}{'@' + content_digest[:12] if multiple else ''}.yaml"

    pending: list[tuple[str, dict]] = []
    for digest in sorted(pinned_by_digest):
        pinned = pinned_by_digest[digest]
        base = f"definitions/{_segment(digest)}"
        files[f"{base}/agent.yaml"] = pinned.definition_bytes
        for path, data in sorted(pinned.files.items()):
            files[f"{base}/files/{_relpath(path)}"] = data
        for server, data in sorted(pinned.mcp_bytes.items()):
            files[f"{base}/mcp/{_segment(server)}.yaml"] = data
        if pinned.overrides_bytes:
            files[f"{base}/overlay.json"] = pinned.overrides_bytes
        model_key = keep(models, pinned.profile)
        sandbox_key = keep(sandboxes, pinned.sandbox) if pinned.sandbox is not None else None
        pending.append(
            (
                base,
                {
                    "agent_id": pinned.agent.id,
                    "variant": pinned.variant,
                    "definition_digest": pinned.definition_digest,
                    "profile_digest": pinned.profile_digest,
                    "sandbox_digest": pinned.sandbox_digest,
                    "git_rev": pinned.git_rev,
                    "dirty": pinned.dirty,
                    "mcp_servers": sorted(pinned.mcp_bytes),
                    "has_overlay": bool(pinned.overrides_bytes),
                    "_model": (pinned.profile.id, model_key),
                    "_sandbox": (pinned.sandbox.id, sandbox_key) if pinned.sandbox is not None else None,
                },
            )
        )
    for pid, contents in models.items():
        for content_digest, data in contents.items():
            files[where("models", models, pid, content_digest)] = data
    for pid, contents in sandboxes.items():
        for content_digest, data in contents.items():
            files[where("sandboxes", sandboxes, pid, content_digest)] = data
    for base, info in pending:
        model_id, model_key = info.pop("_model")
        info["model_profile"] = where("models", models, model_id, model_key)
        sandbox = info.pop("_sandbox")
        info["sandbox_profile"] = where("sandboxes", sandboxes, *sandbox) if sandbox else None
        files[f"{base}/definition.json"] = _json(info)
    return files


def _run_files(ledger: Ledger, artifacts, run_id: str) -> dict[str, bytes]:
    base = f"runs/{_segment(run_id)}"
    detail = ledger.get(run_id)
    files: dict[str, bytes] = {}
    if detail is None:
        return files
    files[f"{base}/events.jsonl"] = _jsonl(
        {"seq": e.seq, "type": e.type, "ts": e.ts, "payload": e.payload}
        for e in sorted(detail.events, key=lambda e: e.seq)
    )
    index = []
    for n, ref in enumerate(ledger.artifacts(run_id), start=1):
        try:
            data = artifacts.read(ref)
        except ArtifactError as exc:
            index.append(
                {"name": ref.name, "digest": ref.digest, "size": ref.size, "mime": ref.mime, "error": exc.code}
            )
            continue
        if ref.name == MANIFEST_ARTIFACT and f"{base}/manifest.json" not in files:
            files[f"{base}/manifest.json"] = data
            continue
        if ref.name == TRANSCRIPT_NAME and f"{base}/transcript.jsonl" not in files:
            files[f"{base}/transcript.jsonl"] = data
            continue
        path = f"artifacts/{n:02d}-{_file_name(ref.name)}"
        files[f"{base}/{path}"] = data
        index.append({"name": ref.name, "digest": ref.digest, "size": ref.size, "mime": ref.mime, "path": path})
    files[f"{base}/artifacts.json"] = _json(index)
    return files


def _scores_csv(ledger: Ledger, record, slots) -> bytes:
    external: dict[str, list[dict]] = {}
    for s in ledger.experiment_scores(record.id):
        external.setdefault(s["run_id"], []).append(s)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(SCORE_COLUMNS)
    for slot in slots:
        if slot.run_id is None:
            continue
        head = [record.id, slot.arm, slot.seed, slot.noise, slot.repeat, slot.split or "", slot.attempt, slot.run_id]
        head.append(slot.ending or "")
        rows = [(f"{r['metric']}@{r['version']}", r["value"]) for r in ledger.run_scores(slot.run_id, latest_only=True)]
        rows += [(s["metric"], s["value"]) for s in sorted(external.get(slot.run_id, []), key=lambda s: s["metric"])]
        for metric, value in rows:
            writer.writerow([*head, metric, "" if value is None else repr(float(value))])
    return out.getvalue().encode()


# --- secrets ---


def known_secrets(files: Mapping[str, bytes], env: Mapping[str, str]) -> list[bytes]:
    """Values of the secrets this process can see, longest first (each also in its JSON-escaped form)."""
    names = {n for n in env if _SECRET_NAME.search(n)}
    for path, data in files.items():
        if path.startswith(("profiles/", "definitions/")):
            names.update(m.group(1).decode() for m in _ENV_REF.finditer(data))
    values: set[bytes] = set()
    for name in names:
        value = env.get(name, "")
        if len(value) >= MIN_SECRET_CHARS:
            values.add(value.encode())
            values.add(json.dumps(value, ensure_ascii=False)[1:-1].encode())
    return sorted(values, key=lambda v: (-len(v), v))


def _find(files: Mapping[str, bytes], needles: list[bytes]) -> list[str]:
    return sorted(p for p, data in files.items() if any(n in data for n in needles))


# --- assembling ---


def _readme(record, spec_digest: str, redacted: list[str]) -> bytes:
    lines = [
        f"# MAEF experiment export: {record.id}",
        "",
        f"- experiment id: `{record.id}` (spec `{record.spec_id}`)",
        f"- spec digest: `{spec_digest}`",
        f"- status: `{record.status}`" + (f" (stop reason: `{record.stop_reason}`)" if record.stop_reason else ""),
        f"- maef version: `{_maef_version()}`",
        "",
        "Everything here is plain text (JSON, JSONL, CSV, YAML, Markdown), except run artifacts, which are the",
        "original bytes. Nothing needs MAEF to read.",
        "",
        "## Layout",
        "",
        "- `spec.yaml`: the experiment spec as submitted.",
        "- `experiment.json`: the store record (status, stop reason, arms) and every slot with its split and attempt.",
        "- `scores.csv`: one row per run and metric. Columns: " + ", ".join(f"`{c}`" for c in SCORE_COLUMNS) + ".",
        "  `metric` is `name@version` for registry metrics, a bare name for scores posted from outside. Empty `value`:",
        "  the metric could not be computed for that run.",
        "- `results.csv`: one row per run, the table `maef experiment results` prints (columns in docs/CONTRACTS.md);",
        "  `maef_api.analysis.load_experiment` reads it into a DataFrame.",
        "- `report.md`, `report.json`: the statistical report (the stored one, or built from the stored data).",
        "- `definitions/<definition digest>/`: each distinct agent definition the runs used, as pinned at admission",
        "  (`agent.yaml`, `files/`, `mcp/`, `overlay.json` when an overlay was applied; `definition.json` names the",
        "  variant and the profiles).",
        "- `profiles/models/`, `profiles/sandboxes/`: the model and sandbox profiles the runs used. Credentials appear",
        "  as references only (for example `env:OPENROUTER_API_KEY`), never as values.",
        "- `runs/<run id>/`: `manifest.json` (the run's recorded conditions), `events.jsonl` (ordered by `seq`),",
        "  `transcript.jsonl` when recorded, `artifacts.json` (an index) and `artifacts/` (original bytes).",
        "- `ro-crate-metadata.json`: an RO-Crate 1.1 description of every file (format, size, sha256) and the",
        "  provenance (W3C PROV via Process Run Crate): spec, definition and model profile, each run, scoring, report.",
        "  It does not list itself or `SHA256SUMS`.",
        "- `CITATION.cff`: how to cite this bundle (CFF 1.2.0).",
        "- `SHA256SUMS`: the checksum of every other file.",
        "",
        "## Verify",
        "",
        "From this folder (after unpacking the `.tar.gz`, if it is one):",
        "",
        "```",
        "sha256sum -c SHA256SUMS",
        "```",
        "",
        "The export is deterministic: exporting the same stored experiment again gives identical files.",
    ]
    if redacted:
        lines += [
            "",
            "## Redaction",
            "",
            "Values of secrets known to the exporting process were found in the files below and replaced with",
            "`[REDACTED]` (the checksums are of the redacted files):",
            "",
            *[f"- `{p}`" for p in redacted],
        ]
    return ("\n".join(lines) + "\n").encode()


def build_bundle(
    ledger: Ledger,
    artifacts,
    runs,
    experiment_id: str,
    *,
    allow_running: bool = False,
    redact: bool = False,
    env: Mapping[str, str] | None = None,
    author: crate.Author | None = None,
    license_id: str | None = None,
) -> dict[str, bytes]:
    """The bundle as {relative path: bytes}. Raises `ExperimentError`: 404 unknown, 409 `experiment_not_run`,
    409 `experiment_running` (without `allow_running`), 409 `export_contains_secret` (without `redact`)."""
    env = os.environ if env is None else env
    license_id = crate.check_license(license_id) or crate.default_license()
    record = service.get(ledger, experiment_id)
    slots = ledger.experiment_slots(experiment_id)
    run_ids = sorted({s.run_id for s in slots if s.run_id})
    if record.status == "planned" or not run_ids:
        raise ExperimentError(
            409, "experiment_not_run", f"Experiment {experiment_id} has never run: nothing to export."
        )
    if record.status == "running" and not allow_running:
        raise ExperimentError(
            409,
            "experiment_running",
            f"Experiment {experiment_id} is still running (allow it to export a partial bundle).",
        )
    facts = ledger.experiment_run_facts(experiment_id)

    files: dict[str, bytes] = {
        "spec.yaml": ledger.experiment_spec(experiment_id) or b"",
        "experiment.json": _json(
            {**record.model_dump(mode="json"), "slots": [s.model_dump(mode="json") for s in slots]}
        ),
    }
    files.update(_report_files(ledger, artifacts, runs, record, facts))
    pinned_by_digest: dict = {}
    run_definitions: dict[str, str] = {}
    for run_id in run_ids:
        task = ledger.run_task(run_id)
        if task is not None and task.pinned is not None:
            run_definitions[run_id] = task.pinned.definition_digest
            pinned_by_digest.setdefault(task.pinned.definition_digest, task.pinned)
        files.update(_run_files(ledger, artifacts, run_id))
    files.update(_collect_definitions(pinned_by_digest))
    files["scores.csv"] = _scores_csv(ledger, record, slots)  # after the report: building it scores the runs
    files["results.csv"] = results_service.to_csv(
        results_service.build_table(ledger, artifacts, record.id, runs=runs)
    ).encode()

    needles = known_secrets(files, env)
    hits = _find(files, needles)
    if hits and not redact:
        raise ExperimentError(
            409,
            "export_contains_secret",
            "The bundle would contain the value of a secret known to the exporter, in: "
            + ", ".join(hits)
            + ". Nothing was written. Pass redact to replace it with [REDACTED].",
            files=hits,
        )
    for path in hits:
        for needle in needles:
            files[path] = files[path].replace(needle, REDACTED)
    files["README.md"] = _readme(record, record.spec_digest, hits)
    files.update(
        crate.build(
            files,
            record=record,
            facts=facts,
            run_definitions=run_definitions,
            maef_version=_maef_version(),
            author=author,
            license_id=license_id,
        )
    )
    leftover = _find(files, needles)
    if leftover:  # not reachable by design (README holds paths only): refuse rather than write it
        raise ExperimentError(409, "export_contains_secret", "A secret value remains in: " + ", ".join(leftover))
    sums = "".join(f"{hashlib.sha256(files[p]).hexdigest()}  {p}\n" for p in sorted(files))
    files["SHA256SUMS"] = sums.encode()
    return files


def verify_checksums(files: Mapping[str, bytes]) -> list[str]:
    """Paths whose bytes do not match SHA256SUMS, or that it does not list (and listed ones that are missing)."""
    listed = {}
    for line in files["SHA256SUMS"].decode().splitlines():
        digest, _, path = line.partition("  ")
        listed[path] = digest
    bad = [p for p, d in listed.items() if p not in files or hashlib.sha256(files[p]).hexdigest() != d]
    return sorted([*bad, *(p for p in files if p != "SHA256SUMS" and p not in listed)])


def to_tar_gz(files: Mapping[str, bytes], root: str) -> bytes:
    """A reproducible tarball: entries (folders 0755, files 0644) sorted by path under `root/`, mtime 0, uid/gid 0,
    no owner names, and a gzip header with no time and no file name."""
    entries: dict[str, bytes | None] = {root: None}
    for path, data in files.items():
        parts = path.split("/")
        for i in range(1, len(parts)):
            entries.setdefault(f"{root}/{'/'.join(parts[:i])}", None)
        entries[f"{root}/{path}"] = data
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name in sorted(entries):
            data = entries[name]
            info = tarfile.TarInfo(name)
            info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
            if data is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            else:
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


def export_tar_gz(ledger: Ledger, artifacts, runs, experiment_id: str, **options) -> bytes:
    return to_tar_gz(build_bundle(ledger, artifacts, runs, experiment_id, **options), experiment_id)
