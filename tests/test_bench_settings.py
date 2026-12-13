"""Settings task family: reference rules, variant sampling, hidden cases, task text, grader source and the
`maef bench variant` CLI. The `oci` tests run the reference and a trivial solution through the real grader."""

import inspect
import textwrap

import pytest

from maef_api.bench import grade
from maef_api.bench.families import FAMILIES
from maef_api.bench.families.settings import (
    CANONICAL,
    CANONICAL_NAMES,
    Settings,
    _reference_number,
    reference_parse,
)
from maef_api.cli import main
from maef_api.sandbox import detect_sandbox

FAM = Settings()
SANDBOX = detect_sandbox()
NOISE = (0, 1, 2)


def test_family_is_registered():
    assert FAMILIES["settings"].id == "settings"
    assert isinstance(FAMILIES["settings"], Settings)


def test_noise_zero_is_canonical():
    v = FAM.sample(3, 0)
    assert v.params == CANONICAL
    assert v.names == CANONICAL_NAMES
    assert FAM.deliverables(v) == ["confparse.py", "test_confparse.py", "NOTES.md"]


@pytest.mark.parametrize("noise", NOISE)
def test_sampling_is_deterministic(noise):
    for seed in (0, 5, 99):
        assert FAM.sample(seed, noise) == FAM.sample(seed, noise)
        assert FAM.hidden_cases(FAM.sample(seed, noise)) == FAM.hidden_cases(FAM.sample(seed, noise))
        assert FAM.render_task(FAM.sample(seed, noise)) == FAM.render_task(FAM.sample(seed, noise))


def test_noise_one_changes_numbers_and_names():
    for seed in range(30):
        v = FAM.sample(seed, 1)
        assert v.params["comment_char"] in (";", "//", "|")
        assert v.params["separator"] in (":", "=>", "->")
        assert (v.params["bool_true"], v.params["bool_false"]) in (
            ("yes", "no"),
            ("on", "off"),
            ("enabled", "disabled"),
        )
        assert v.params["inline_comments"] is False
        assert v.params["default_section"] is None


def test_noise_two_also_changes_rules():
    for seed in range(30):
        v = FAM.sample(seed, 2)
        assert v.params["inline_comments"] is True
        assert v.params["duplicates"] == "last"
        assert v.params["default_section"] in ("default", "general", "top")


@pytest.mark.parametrize("noise", NOISE)
def test_hidden_cases_are_fifteen_and_valid_for_the_reference(noise):
    for seed in range(20):
        v = FAM.sample(seed, noise)
        cases = FAM.hidden_cases(v)
        assert len(cases) == 15
        assert len({c["name"] for c in cases}) == 15
        for c in cases:
            if c["expected"] == "ValueError":
                with pytest.raises(ValueError):
                    reference_parse(c["text"], v.params)
            else:
                assert reference_parse(c["text"], v.params) == c["expected"]


def test_rules_actually_differ_between_noise_levels():
    plain = {c["name"]: c["expected"] for c in FAM.hidden_cases(FAM.sample(0, 0))}
    noisy = {c["name"]: c["expected"] for c in FAM.hidden_cases(FAM.sample(0, 2))}
    assert plain["key outside a section"] == "ValueError"
    assert isinstance(noisy["key outside a section"], dict)
    assert plain["duplicate key in a section"] == "ValueError"
    assert noisy["duplicate key in a section"] == {"s": {"k": 2}}
    assert plain["inline comment after a value"] == {"s": {"k": "1 # note"}}
    assert noisy["inline comment after a value"] == {"s": {"k": 1}}


def test_number_typing_is_strict():
    assert _reference_number("+4") == 4 and type(_reference_number("+4")) is int
    assert _reference_number("3.0") == 3.0 and type(_reference_number("3.0")) is float
    for not_a_number in ("", "1_000", "1e3", "inf", "nan", "3.", ".5", "0x10"):
        assert _reference_number(not_a_number) is None


def test_render_task_has_the_variant_rules():
    v = FAM.sample(11, 2)
    text = FAM.render_task(v)
    for label in ("R1.", "R5.", "R6.", "R8.", "D1.", "D2.", "D3.", "## Deliverables", "## How this will be judged"):
        assert label in text
    assert f"`{v.names['function']}(text: str) -> dict`" in text
    assert f"module named `{v.names['module']}`" in text
    for value in (v.params["separator"], v.params["comment_char"], v.params["bool_true"], v.params["bool_false"]):
        assert value in text
    assert "Inline comments" in text and "the last value wins" in text


def test_render_task_canonical():
    text = FAM.render_task(FAM.sample(3, 0))
    assert "no inline comments" in text
    assert "A key before any section header is an error." in text


def test_grader_source_compiles_and_names_the_module():
    v = FAM.sample(6, 2)
    src = FAM.grader_source(v)
    compile(src, "grade.py", "exec")
    assert f'MODULE, FUNCTION = "{v.names["module"]}", "{v.names["function"]}"' in src
    assert "__MODULE__" not in src and "__FUNCTION__" not in src
    assert "/grader/cases.json" in src


def test_cli_variant_for_the_new_family(capsys):
    assert main(["bench", "variant", "--family", "settings", "--seed", "4", "--noise", "1"]) == 0
    assert capsys.readouterr().out == FAM.render_task(FAM.sample(4, 1)) + "\n"


# --- the real container grader -------------------------------------------------------------------

requires_runtime = pytest.mark.skipif(SANDBOX is None, reason="no podman or docker runtime found")


def reference_module(v) -> str:
    """A deliverable that is the reference rules exposed under the variant's module and function names."""
    body = (
        textwrap.dedent(inspect.getsource(reference_parse))
        + "\n\n"
        + textwrap.dedent(inspect.getsource(_reference_number))
    )
    return body + "\n\n" + f"def {v.names['function']}(text):\n    return reference_parse(text, {v.params!r})\n"


@pytest.mark.oci
@requires_runtime
@pytest.mark.parametrize("seed, noise", [(0, 0), (7, 2)])
def test_reference_solution_passes_every_hidden_case(tmp_path, seed, noise):
    v = FAM.sample(seed, noise)
    cases = FAM.hidden_cases(v)
    art = tmp_path / "artifacts"
    art.mkdir()
    (art / f"{v.names['module']}.py").write_text(reference_module(v), encoding="utf-8")
    res = grade.run_grader(FAM.grader_source(v), cases, art)
    assert "error" not in res, res
    assert res["total"] == len(cases)
    assert res["passed"] == len(cases) and res["failed"] == 0, res["errors"]


@pytest.mark.oci
@requires_runtime
def test_trivial_solution_fails_at_least_95_percent(tmp_path):
    v = FAM.sample(0, 0)
    cases = FAM.hidden_cases(v)
    art = tmp_path / "artifacts"
    art.mkdir()
    (art / f"{v.names['module']}.py").write_text(f"def {v.names['function']}(text):\n    return {{}}\n")
    res = grade.run_grader(FAM.grader_source(v), cases, art)
    assert "error" not in res, res
    assert res["failed"] >= 0.95 * len(cases), res
