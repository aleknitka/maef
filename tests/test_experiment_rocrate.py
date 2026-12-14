"""RO-Crate 1.1 + PROV metadata and CITATION.cff on export bundles (5.2)."""

# ruff: noqa: F811  # pytest fixtures are imported and then named as parameters

import hashlib
import json
import subprocess
from urllib.parse import unquote

import pytest
import yaml

from maef_api.client import MaefClientError
from test_experiment_cli import fake  # noqa: F401  # the fixture
from test_experiment_export import PLANTED, export_dir, finished, read_dir, read_tar  # noqa: F401

AUTHOR = (
    "--author-name",
    "Ada Lovelace",
    "--author-orcid",
    "0000-0002-1825-0097",
    "--author-affiliation",
    "Analytical Engines",
)
UNLISTED = {"ro-crate-metadata.json", "SHA256SUMS"}  # the descriptor and the file that holds its hash


def crate_of(files: dict[str, bytes]) -> dict:
    return json.loads(files["ro-crate-metadata.json"])


def entities(files) -> dict[str, dict]:
    return {e["@id"]: e for e in crate_of(files)["@graph"]}


def as_list(value) -> list:
    return value if isinstance(value, list) else [] if value is None else [value]


def ids(value) -> list[str]:
    return [v["@id"] for v in as_list(value)]


def exported(fake, exp, tmp_path, *flags, name="out") -> dict[str, bytes]:
    assert export_dir(fake, exp, tmp_path / name, *flags) == 0
    return read_dir(tmp_path / name)


def test_rocrate_structure_lists_every_file_with_hash_and_size(finished, tmp_path):
    fake, exp = finished
    files = exported(fake, exp, tmp_path)
    doc = crate_of(files)
    assert doc["@context"][0] == "https://w3id.org/ro/crate/1.1/context"
    graph = entities(files)
    assert list(graph)[:2] == ["ro-crate-metadata.json", "./"]
    assert graph["ro-crate-metadata.json"]["about"] == {"@id": "./"}
    assert graph["ro-crate-metadata.json"]["conformsTo"] == {"@id": "https://w3id.org/ro/crate/1.1"}
    root = graph["./"]
    assert (
        exp in root["name"] and root["description"] and root["license"] and root["citation"] == {"@id": "CITATION.cff"}
    )
    last_end = max(e["endTime"] for e in graph.values() if e.get("@id", "").startswith("#run-"))
    assert root["datePublished"] == last_end  # from the stored times, never the clock
    listed = {
        i[:-1] if i.endswith("/") else i for i, e in graph.items() if e["@type"] in ("File", "Dataset") and i != "./"
    }
    assert {unquote(i) for i in listed} == {p for p in files if p not in UNLISTED} | {
        d for p in files for d in {"/".join(p.split("/")[:n]) for n in range(1, p.count("/") + 1)}
    }
    for path, data in files.items():
        if path in UNLISTED:
            assert path != "SHA256SUMS" or "SHA256SUMS" not in graph
            continue
        entity = graph[path]
        assert entity["@type"] == "File" and entity["name"] and entity["encodingFormat"]
        assert entity["contentSize"] == str(len(data)) and entity["sha256"] == hashlib.sha256(data).hexdigest()
    assert "ro-crate-metadata.json" not in {e["sha256"] for e in graph.values() if "sha256" in e}
    for e in graph.values():  # every reference resolves
        for key, value in e.items():
            if key.startswith("@") or key == "conformsTo":
                continue
            for ref in ids(value) if isinstance(value, (dict, list)) else []:
                assert ref in graph or ref.startswith("http://schema.org/"), (e["@id"], key, ref)
    assert {d["@type"] for p, d in graph.items() if p.endswith("/")} == {"Dataset"}
    reachable, todo = set(), ids(root["hasPart"])
    while todo:
        i = todo.pop()
        if i not in reachable:
            reachable.add(i)
            todo += ids(graph[i].get("hasPart"))
    assert {i for i, e in graph.items() if e["@type"] in ("File", "Dataset") and i != "./"} == reachable
    sums = files["SHA256SUMS"].decode()
    for name in ("ro-crate-metadata.json", "CITATION.cff"):
        assert f"{hashlib.sha256(files[name]).hexdigest()}  {name}" in sums


def test_rocrate_prov_chain_links_spec_runs_scoring_and_report(finished, tmp_path):
    fake, exp = finished
    files = exported(fake, exp, tmp_path)
    graph = entities(files)
    run_ids = sorted({s["run_id"] for s in fake.client.experiment_get(exp)["slots"]})
    maef = graph["#maef"]
    assert maef["@type"] == "SoftwareApplication" and maef["name"] == "MAEF" and maef["version"]
    for run_id in run_ids:
        action = graph[f"#run-{run_id}"]
        assert action["@type"] == "CreateAction" and action["startTime"] < action["endTime"]
        assert "spec.yaml" in ids(action["object"]) and any(i.endswith("/agent.yaml") for i in ids(action["object"]))
        assert f"runs/{run_id}/events.jsonl" in ids(action["result"])
        assert "#maef" in ids(action["instrument"]) and "#maef" in ids(action["agent"])
        model = [i for i in ids(action["instrument"]) if i.startswith("#model-")]
        assert len(model) == 1 and graph[model[0]]["@type"] == "SoftwareApplication"
        assert ids(graph[model[0]]["subjectOf"])[0].startswith("profiles/models/")
        assert f"#run-{run_id}" in ids(graph["./"]["mentions"])
    scoring, reporting = graph["#scoring"], graph["#reporting"]
    assert sorted(ids(scoring["prov:wasInformedBy"])) == [f"#run-{r}" for r in run_ids]
    assert ids(scoring["result"]) == ["scores.csv"]
    assert ids(reporting["prov:wasInformedBy"]) == ["#scoring"] and "scores.csv" in ids(reporting["object"])
    assert ids(reporting["result"]) == ["report.json", "report.md"]
    assert all(f"runs/{r}/" in ids(scoring["object"]) for r in run_ids)
    assert "prov" in crate_of(files)["@context"][1]


def test_rocrate_person_is_omitted_by_default_and_present_with_flags(finished, tmp_path):
    fake, exp = finished
    plain = exported(fake, exp, tmp_path, name="plain")
    assert not [e for e in entities(plain).values() if e["@type"] == "Person"]
    assert "author" not in entities(plain)["./"]
    assert not any(ids(e.get("agent")) != ["#maef"] for e in entities(plain).values() if e["@type"] == "CreateAction")
    cff = yaml.safe_load(plain["CITATION.cff"])
    assert cff["authors"] == [{"name": "The MAEF Authors"}]  # the project's team name from pyproject
    named = exported(fake, exp, tmp_path, *AUTHOR, name="named")
    graph = entities(named)
    person = graph["https://orcid.org/0000-0002-1825-0097"]
    assert (
        person["@type"] == "Person"
        and person["name"] == "Ada Lovelace"
        and person["affiliation"] == "Analytical Engines"
    )
    assert ids(graph["./"]["author"]) == [person["@id"]]
    assert all(person["@id"] in ids(e["agent"]) for e in graph.values() if e["@type"] == "CreateAction")
    assert yaml.safe_load(named["CITATION.cff"])["authors"] == [
        {"family-names": "Lovelace", "given-names": "Ada", "orcid": person["@id"], "affiliation": "Analytical Engines"}
    ]
    only_name = exported(fake, exp, tmp_path, "--author-name", "Plato", name="only")
    assert entities(only_name)["#person-" + hashlib.sha256(b"Plato").hexdigest()[:12]]["@type"] == "Person"


def test_rocrate_bad_author_is_refused(finished, tmp_path):
    fake, exp = finished
    assert export_dir(fake, exp, tmp_path / "a", "--author-orcid", "0000-0002-1825-0097") == 2
    assert export_dir(fake, exp, tmp_path / "b", "--author-name", "A", "--author-orcid", "nope") == 2
    assert not (tmp_path / "a").exists() and not (tmp_path / "b").exists()
    with pytest.raises(MaefClientError) as caught:
        fake.client.experiment_export(exp, license="not a licence")
    assert caught.value.status == 422 and caught.value.code == "export_bad_license"


def test_rocrate_license_default_and_override(finished, tmp_path):
    fake, exp = finished
    default = exported(fake, exp, tmp_path, name="d")
    graph = entities(default)
    assert graph["./"]["license"] == {"@id": "https://spdx.org/licenses/Apache-2.0.html"}
    assert graph["https://spdx.org/licenses/Apache-2.0.html"]["identifier"] == "Apache-2.0"
    assert yaml.safe_load(default["CITATION.cff"])["license"] == "Apache-2.0"
    mit = exported(fake, exp, tmp_path, "--license", "MIT", name="m")
    assert entities(mit)["./"]["license"] == {"@id": "https://spdx.org/licenses/MIT.html"}
    assert yaml.safe_load(mit["CITATION.cff"])["license"] == "MIT"
    url = exported(fake, exp, tmp_path, "--license", "https://example.org/terms", name="u")
    assert entities(url)["./"]["license"] == {"@id": "https://example.org/terms"}
    cff = yaml.safe_load(url["CITATION.cff"])
    assert cff["license-url"] == "https://example.org/terms" and "license" not in cff


def test_rocrate_citation_cff_has_the_required_keys(finished, tmp_path):
    fake, exp = finished
    for flags in ((), AUTHOR):
        cff = yaml.safe_load(exported(fake, exp, tmp_path, *flags, name="x" + str(len(flags)))["CITATION.cff"])
        assert cff["cff-version"] == "1.2.0" and cff["message"] and exp in cff["title"]
        assert cff["authors"] and all(a.get("name") or a.get("family-names") for a in cff["authors"])
        assert cff["type"] == "dataset" and len(cff["date-released"]) == 10


def test_rocrate_export_is_byte_identical_and_the_tarball_matches(finished, tmp_path):
    fake, exp = finished
    one = exported(fake, exp, tmp_path, *AUTHOR, "--license", "MIT", name="1")
    two = exported(fake, exp, tmp_path, *AUTHOR, "--license", "MIT", name="2")
    assert one == two
    raw = json.loads(one["ro-crate-metadata.json"])
    assert (
        one["ro-crate-metadata.json"].decode() == json.dumps(raw, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )
    assert read_tar(fake.client.experiment_export(exp, author_name="Ada Lovelace", license="MIT")) == read_tar(
        fake.client.experiment_export(exp, author_name="Ada Lovelace", license="MIT")
    )


def test_rocrate_holds_no_git_config_value_or_email(finished, tmp_path, monkeypatch):
    fake, exp = finished
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Env Person")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "env.person@example.org")
    monkeypatch.setenv("USER", "someoneelse")
    files = exported(fake, exp, tmp_path)
    values = {"Env Person", "env.person@example.org"}
    for key in ("user.name", "user.email"):
        out = subprocess.run(["git", "config", key], capture_output=True, text=True, check=False).stdout.strip()
        if out:
            values.add(out)
    for name in ("ro-crate-metadata.json", "CITATION.cff"):
        text = files[name].decode()
        assert not any(v in text for v in values) and "@" not in text.replace("@id", "").replace("@type", "").replace(
            "@context", ""
        ).replace("@graph", "")  # no email-like text at all


def test_rocrate_secret_scan_covers_the_new_files(finished, tmp_path, monkeypatch):
    fake, exp = finished
    monkeypatch.setenv("OPENROUTER_API_KEY", PLANTED)
    with pytest.raises(MaefClientError) as caught:
        fake.client.experiment_export(exp, author_name=PLANTED)
    assert caught.value.status == 409 and caught.value.code == "export_contains_secret"
    assert PLANTED not in str(caught.value)


def test_rocrate_validates_at_the_ro_crate_1_1_required_level(finished, tmp_path):
    pytest.importorskip("rocrate_validator", reason="roc-validator is a dev dependency (uv sync); not installed")
    from rocrate_validator import services
    from rocrate_validator.models import Severity, ValidationSettings

    fake, exp = finished
    exported(fake, exp, tmp_path, *AUTHOR, name="crate")
    result = services.validate(
        ValidationSettings(
            rocrate_uri=str(tmp_path / "crate"),
            profile_identifier="ro-crate-1.1",
            requirement_severity=Severity.REQUIRED,
            disable_remote_crate_download=True,
        )
    )
    assert result.passed(), [(i.check.identifier, i.message) for i in result.get_issues()]
