"""RO-Crate 1.1 metadata and CITATION.cff for an experiment export bundle (maef#469).

`ro-crate-metadata.json` describes every file of the bundle as a `File` data entity (`encodingFormat`,
`contentSize`, `sha256`) and every folder as a `Dataset`. Provenance follows the Process Run Crate conventions,
with W3C PROV-O terms (`prov:wasInformedBy`) for the links RO-Crate has no term for:

    spec.yaml + definition + model profile --(CreateAction per run, instrument MAEF + model profile)--> runs/<id>/*
    runs/<id>/ --(CreateAction "scoring")--> scores.csv --(CreateAction "reporting")--> report.md, report.json

Determinism: no clock. Dates are the stored run and experiment times; entities are in a fixed order (descriptor,
root, then by `@id`), lists are sorted, and the file is written with sorted keys.

Circularity: the crate cannot contain its own hash, so the descriptor (`ro-crate-metadata.json`) is not a data
entity; `SHA256SUMS` is computed after the crate and holds the crate's hash, so it is not listed in the crate
either. Every other file of the bundle, `CITATION.cff` included, is listed with its hash.

Privacy: the person comes only from the `Author` the caller passes (CLI flags or API query parameters). Nothing is
read from git config, the OS user or the environment.
"""

import hashlib
import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import yaml

from .service import ExperimentError

CRATE_NAME = "ro-crate-metadata.json"
CITATION_NAME = "CITATION.cff"
CRATE_PROFILE = "https://w3id.org/ro/crate/1.1"
_CONTEXT = [
    "https://w3id.org/ro/crate/1.1/context",
    {
        "prov": "http://www.w3.org/ns/prov#",
        "sha256": "https://w3id.org/ro/terms/workflow-run#sha256",
    },
]
_ORCID = re.compile(r"^(?:https://orcid\.org/)?(\d{4}-\d{4}-\d{4}-\d{3}[\dX])$")
_SPDX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,63}$")
_URL = re.compile(r"^https?://[^\s]+$")
_FORMATS = {
    ".md": "text/markdown",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".csv": "text/csv",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".cff": "application/yaml",
}
_DESCRIPTIONS = {
    "README.md": "What this bundle contains and how to verify it.",
    "spec.yaml": "The experiment spec as submitted.",
    "experiment.json": "The stored experiment record and every slot.",
    "scores.csv": "One row per run and metric.",
    "report.md": "The statistical report, as Markdown.",
    "report.json": "The statistical report, as JSON.",
    CITATION_NAME: "How to cite this bundle (Citation File Format 1.2.0).",
}
_RUN_FILES = {
    "manifest.json": "The run's recorded conditions.",
    "events.jsonl": "The run's events, ordered by seq.",
    "transcript.jsonl": "The run's transcript.",
    "artifacts.json": "Index of the run's artifacts.",
}
_DIR_NAMES = {
    "definitions": ("Agent definitions", "Each distinct agent definition the runs used, as pinned at admission."),
    "profiles": ("Profiles", "The model and sandbox profiles the runs used."),
    "profiles/models": ("Model profiles", "Model profiles the runs used (credentials as references only)."),
    "profiles/sandboxes": ("Sandbox profiles", "Sandbox profiles the runs used."),
    "runs": ("Runs", "One folder per run."),
}
_FALLBACK_AUTHOR = "MAEF contributors"
_STATUS = {
    "succeeded": "http://schema.org/CompletedActionStatus",
    "failed": "http://schema.org/FailedActionStatus",
}


@dataclass(frozen=True)
class Author:
    """The person an export is attributed to; given explicitly by the caller, never discovered."""

    name: str
    orcid: str | None = None  # a bare ORCID iD or its https://orcid.org/ URL
    affiliation: str | None = None


def make_author(name: str | None, orcid: str | None, affiliation: str | None) -> Author | None:
    """None when nothing was given. Raises 422 `export_bad_author` for an ORCID or an affiliation without a name,
    a malformed ORCID iD, or control characters."""
    name, orcid, affiliation = (v.strip() if v else None for v in (name, orcid, affiliation))
    if not (name or orcid or affiliation):
        return None
    if not name:
        raise ExperimentError(422, "export_bad_author", "An author ORCID or affiliation needs an author name.")
    for value in (name, orcid, affiliation):
        if value and (len(value) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ExperimentError(422, "export_bad_author", "An author field is too long or has control characters.")
    if orcid:
        match = _ORCID.match(orcid)
        if match is None:
            raise ExperimentError(422, "export_bad_author", "The author ORCID is not an iD like 0000-0002-1825-0097.")
        orcid = "https://orcid.org/" + match.group(1)
    return Author(name, orcid or None, affiliation or None)


def check_license(value: str | None) -> str | None:
    """A licence as given: an SPDX id or an http(s) URL. Raises 422 `export_bad_license` otherwise."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    if _SPDX.match(value) or (_URL.match(value) and len(value) <= 300):
        return value
    raise ExperimentError(422, "export_bad_license", "The licence must be an SPDX id (Apache-2.0) or an http(s) URL.")


def _project_root() -> Path | None:
    for parent in Path(__file__).resolve().parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return None


def _project_table() -> dict:
    root = _project_root()
    if root is None:
        return {}
    try:
        return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")).get("project", {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def default_license() -> str | None:
    """The project's SPDX id: pyproject `license` of the checkout this code runs from, else the installed
    distribution's `License-Expression`. None when neither names one (the bundle then states no licence)."""
    value = _project_table().get("license")
    if isinstance(value, str) and _SPDX.match(value):
        return value
    from importlib import metadata

    from ..manifest import DISTRIBUTION

    try:
        expr = metadata.metadata(DISTRIBUTION)["License-Expression"]
    except metadata.PackageNotFoundError:
        return None
    return expr if expr and _SPDX.match(expr) else None


def _team_name() -> str:
    for author in _project_table().get("authors", []) or []:
        if isinstance(author, dict) and isinstance(author.get("name"), str) and author["name"].strip():
            return author["name"].strip()
    return _FALLBACK_AUTHOR


def _iri(path: str) -> str:
    return quote(path, safe="/@=+,-._~")


def _format(path: str, mimes: Mapping[str, str]) -> str:
    if path in mimes:
        return mimes[path]
    suffix = "." + path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
    return _FORMATS.get(suffix, "application/octet-stream")


def _mimes(files: Mapping[str, bytes]) -> dict[str, str]:
    """`encodingFormat` of run artifacts as the run recorded it (`runs/<id>/artifacts.json`)."""
    out: dict[str, str] = {}
    for path, data in files.items():
        if path.startswith("runs/") and path.endswith("/artifacts.json") and path.count("/") == 2:
            try:
                index = json.loads(data)
            except ValueError:
                continue
            for item in index if isinstance(index, list) else []:
                if isinstance(item, dict) and item.get("path") and isinstance(item.get("mime"), str) and item["mime"]:
                    out[f"{path.rsplit('/', 1)[0]}/{item['path']}"] = item["mime"]
    return out


def _file_entity(path: str, data: bytes, mimes: Mapping[str, str], names: Mapping[str, str]) -> dict:
    entity = {
        "@id": _iri(path),
        "@type": "File",
        "name": names.get(path, path),
        "encodingFormat": _format(path, mimes),
        "contentSize": str(len(data)),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    parts = path.split("/")
    description = _DESCRIPTIONS.get(path)
    if len(parts) == 3 and parts[0] == "runs":
        description = _RUN_FILES.get(parts[2])
    elif parts[0] == "definitions" and len(parts) == 3:
        description = {
            "agent.yaml": "The agent definition as pinned.",
            "definition.json": "Which variant, profiles and revision this definition was pinned with.",
            "overlay.json": "The overlay applied to the definition.",
        }.get(parts[2])
    if description:
        entity["description"] = description
    return entity


def _dir_entity(path: str, children: list[str], run_names: Mapping[str, str]) -> dict:
    name, description = _DIR_NAMES.get(path, (None, None))
    parts = path.split("/")
    if parts[0] == "runs" and len(parts) == 2:
        name, description = run_names.get(path, f"Run {parts[1]}"), "Events, manifest and artifacts of one run."
    elif parts[0] == "definitions" and len(parts) == 2:
        name, description = f"Definition {parts[1][:12]}", "One pinned agent definition."
    elif parts[-1] == "artifacts":
        name, description = "Run artifacts", "The run's artifacts, original bytes."
    elif parts[-1] == "files":
        name, description = "Definition files", "Files the definition pinned."
    entity = {"@id": _iri(path) + "/", "@type": "Dataset", "name": name or path.rsplit("/", 1)[-1]}
    if description:
        entity["description"] = description
    entity["hasPart"] = [{"@id": c} for c in children]
    return entity


def _slug(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _date(value: str | None) -> str | None:
    return value[:10] if value else None


def build(
    files: Mapping[str, bytes],
    *,
    record,
    facts: list[dict],
    run_definitions: Mapping[str, str],
    maef_version: str,
    author: Author | None,
    license_id: str | None,
) -> dict[str, bytes]:
    """`CITATION.cff` and `ro-crate-metadata.json` for the bundle `files` (everything except SHA256SUMS and these
    two). `run_definitions` maps run id to the definition digest its run was pinned with."""
    cff = _citation(record, facts, author, license_id)
    described = {**files, CITATION_NAME: cff}
    return {
        CITATION_NAME: cff,
        CRATE_NAME: _crate(described, record, facts, run_definitions, maef_version, author, license_id),
    }


def _end(facts: list[dict]) -> str | None:
    ends = [f["finished_at"] for f in facts if f["finished_at"]]
    return max(ends) if ends else None


def _published(record, facts: list[dict]) -> str:
    return _end(facts) or record.created_at


def _citation(record, facts: list[dict], author: Author | None, license_id: str | None) -> bytes:
    if author is not None:
        entry: dict = {}
        parts = author.name.rsplit(" ", 1)
        if len(parts) == 2:
            entry["given-names"], entry["family-names"] = parts
        else:
            entry["family-names"] = author.name
        if author.orcid:
            entry["orcid"] = author.orcid
        if author.affiliation:
            entry["affiliation"] = author.affiliation
    else:
        entry = {"name": _team_name()}
    doc: dict = {
        "cff-version": "1.2.0",
        "message": "If you use this experiment bundle, please cite it as below.",
        "type": "dataset",
        "title": f"MAEF experiment {record.id}: {record.question}"[:300],
        "authors": [entry],
        "date-released": _date(_published(record, facts)),
    }
    if license_id and _SPDX.match(license_id):
        doc["license"] = license_id
    elif license_id:
        doc["license-url"] = license_id
    return yaml.safe_dump(doc, sort_keys=True, allow_unicode=True, default_flow_style=False, width=1000).encode()


def _crate(files, record, facts, run_definitions, maef_version, author, license_id) -> bytes:
    mimes = _mimes(files)
    by_run = {f["run_id"]: f for f in facts}
    run_ids = sorted(r for r in {p.split("/")[1] for p in files if p.startswith("runs/")})
    names: dict[str, str] = {}
    for p in files:
        parts = p.split("/")
        if len(parts) > 3 and parts[0] == "runs" and parts[2] == "artifacts" and p in mimes:
            names[p] = parts[-1]
    ref = lambda path: {"@id": _iri(path)}  # noqa: E731

    entities: dict[str, dict] = {}

    def add(entity: dict) -> str:
        entities[entity["@id"]] = entity
        return entity["@id"]

    # data entities: files, then folders with their direct children
    children: dict[str, set[str]] = {"": set()}
    for path in sorted(files):
        parts = path.split("/")
        for i in range(1, len(parts)):
            folder = "/".join(parts[:i])
            parent = "/".join(parts[: i - 1])
            children.setdefault(parent, set()).add(_iri(folder) + "/")
            children.setdefault(folder, set())
        children.setdefault("/".join(parts[:-1]), set()).add(_iri(path))
        add(_file_entity(path, files[path], mimes, names))
    run_names = {f"runs/{r}": f"Run {r}" for r in run_ids}
    for folder, kids in children.items():
        if folder:
            add(_dir_entity(folder, sorted(kids), run_names))

    # contextual entities
    maef_id = "#maef"
    add({"@id": maef_id, "@type": "SoftwareApplication", "name": "MAEF", "version": maef_version})
    person_id = None
    if author is not None:
        person_id = author.orcid or f"#person-{_slug(author.name)}"
        person: dict = {"@id": person_id, "@type": "Person", "name": author.name}
        if author.affiliation:
            person["affiliation"] = author.affiliation  # text: an Organization entity would want a URL
        add(person)
    license_ref = None
    if license_id:
        url = f"https://spdx.org/licenses/{license_id}.html" if _SPDX.match(license_id) else license_id
        add({"@id": url, "@type": "CreativeWork", "name": license_id, "identifier": license_id})
        license_ref = {"@id": url}

    model_entities: dict[str, str] = {}

    def model_instrument(profile_path: str) -> str:
        if profile_path not in model_entities:
            try:
                profile = yaml.safe_load(files[profile_path]) or {}
            except (KeyError, yaml.YAMLError):
                profile = {}
            label = (
                profile.get("id") if isinstance(profile, dict) and isinstance(profile.get("id"), str) else profile_path
            )
            ent = {
                "@id": f"#model-{_slug(profile_path)}",
                "@type": "SoftwareApplication",
                "name": f"Model profile {label}",
                "description": "The model endpoint profile a run was served under.",
                "subjectOf": ref(profile_path) if profile_path in files else None,
            }
            model = profile.get("model") if isinstance(profile, dict) else None
            if isinstance(model, str) and model:
                ent["version"] = model
            add({k: v for k, v in ent.items() if v is not None})
            model_entities[profile_path] = ent["@id"]
        return model_entities[profile_path]

    # provenance: one action per run, then scoring, then reporting
    actions: list[str] = []
    agents = [{"@id": maef_id}] + ([{"@id": person_id}] if person_id else [])
    run_actions: list[str] = []
    for run_id in run_ids:
        digest = run_definitions.get(run_id)
        obj = [ref("spec.yaml")]
        instruments = [{"@id": maef_id}]
        if digest:
            base = f"definitions/{digest}"
            obj += [ref(p) for p in (f"{base}/agent.yaml", f"{base}/definition.json") if p in files]
            try:
                info = json.loads(files[f"{base}/definition.json"])
            except (KeyError, ValueError):
                info = {}
            profile_path = info.get("model_profile") if isinstance(info, dict) else None
            if isinstance(profile_path, str) and profile_path in files:
                instruments.append({"@id": model_instrument(profile_path)})
        action: dict = {
            "@id": f"#run-{run_id}",
            "@type": "CreateAction",
            "name": f"Run {run_id}",
            "description": f"Execution of one slot of experiment {record.id}.",
            "agent": agents,
            "instrument": sorted(instruments, key=lambda e: e["@id"]),
            "object": sorted(obj, key=lambda e: e["@id"]),
            "result": [ref(p) for p in sorted(files) if p.startswith(f"runs/{run_id}/")],
        }
        fact = by_run.get(run_id, {})
        if fact.get("created_at"):
            action["startTime"] = fact["created_at"]
        if fact.get("finished_at"):
            action["endTime"] = fact["finished_at"]
        if fact.get("status") in _STATUS:
            action["actionStatus"] = {"@id": _STATUS[fact["status"]]}
        run_actions.append(add(action))
    actions += run_actions

    end = _end(facts)
    times = {"startTime": end, "endTime": end} if end else {}
    scoring = add(
        {
            "@id": "#scoring",
            "@type": "CreateAction",
            "name": "Scoring",
            "description": "Metrics computed over the runs' recorded events and artifacts.",
            "agent": agents,
            "instrument": [{"@id": maef_id}],
            "object": [{"@id": _iri(f"runs/{r}") + "/"} for r in run_ids],
            "result": [ref("scores.csv")],
            "prov:wasInformedBy": [{"@id": a} for a in run_actions],
            **times,
        }
    )
    reporting = add(
        {
            "@id": "#reporting",
            "@type": "CreateAction",
            "name": "Reporting",
            "description": "The statistical report over the scores.",
            "agent": agents,
            "instrument": [{"@id": maef_id}],
            "object": [ref("scores.csv"), ref("spec.yaml")],
            "result": [ref("report.json"), ref("report.md")],
            "prov:wasInformedBy": [{"@id": scoring}],
            **times,
        }
    )
    actions += [scoring, reporting]

    root: dict = {
        "@id": "./",
        "@type": "Dataset",
        "name": f"{record.id}: {record.question}"[:300],
        "description": (
            f"Export of MAEF experiment {record.id} (spec {record.spec_id}, status {record.status}): "
            "spec, pinned definitions and profiles, per-run events and artifacts, scores and report."
        ),
        "datePublished": _published(record, facts),
        "identifier": record.id,
        "citation": ref(CITATION_NAME),
        "hasPart": [{"@id": k} for k in sorted(children[""])],
        "mentions": [{"@id": a} for a in actions],
    }
    if license_ref:
        root["license"] = license_ref
    if person_id:
        root["author"] = {"@id": person_id}
    descriptor = {
        "@id": CRATE_NAME,
        "@type": "CreativeWork",
        "about": {"@id": "./"},
        "conformsTo": {"@id": CRATE_PROFILE},
    }
    rest = [entities[k] for k in sorted(entities)]
    graph = [
        {k: (v[0] if isinstance(v, list) and len(v) == 1 else v) for k, v in e.items()}
        for e in (descriptor, root, *rest)
    ]
    doc = {"@context": _CONTEXT, "@graph": graph}
    return (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()
