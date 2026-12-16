"""Importing Inspect AI tasks as MAEF suites (S1.1, maef#595).

The `inspect` extra is optional, so these tests run only where it is installed; they build tasks in memory and
never download a dataset or call a model.
"""

import pytest

from maef_api import cli

pytest.importorskip("inspect_ai")

from inspect_ai import Task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import choice, exact, includes, match, model_graded_qa
from inspect_ai.solver import generate, human_agent, multiple_choice, prompt_template

from maef_api.bench import suites
from maef_api.inspect_import import InspectImportError, map_task

SAMPLES = [
    Sample(input="What is 2+2?", target="4", id="s1"),
    Sample(input="What is the capital of France?", target="Paris", id="s2"),
]


def make_task(**kw):
    base = {"dataset": list(SAMPLES), "scorer": exact(), "solver": generate()}
    base.update(kw)
    return Task(**base)


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("MAEF_HOME", str(tmp_path))
    return tmp_path


def run(capsys, *argv):
    code = cli.main(["task", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


# --- the mapping ---


def test_exact_task_maps_to_a_suite(proj):
    suite = map_task(make_task(), "inspect_evals/arithmetic")
    assert suite.id == "arithmetic"
    task = suite.task
    assert task["id"] == "arithmetic"
    assert task["prompt"] == "{input}"
    assert task["grader"] == {"type": "exact"}
    assert task["source"]["kind"] == "inspect"
    assert task["source"]["task"] == "inspect_evals/arithmetic"
    assert task["source"]["inspect_ai"]
    assert suite.cases[0] == {"id": "s1", "input": "What is 2+2?", "expected": "4"}
    assert suite.cases[1]["expected"] == "Paris"

    # what was written is a valid suite for MAEF's own loader
    directory = proj / "tasks" / suite.id
    directory.mkdir(parents=True)
    for name, text in suite.files().items():
        (directory / name).write_text(text, encoding="utf-8")
    loaded, problems = suites.load_suite(directory, tasks_root=proj / "tasks")
    assert loaded is not None, problems
    assert loaded.task.source["kind"] == "inspect"


def test_choices_are_formatted_in_the_prompt():
    samples = [
        Sample(input="Which is prime?", choices=["4", "7"], target="B", id="m1"),
        Sample(input="Which is even?", choices=["3", "8"], target="B", id="m2"),
    ]
    suite = map_task(
        make_task(dataset=samples, solver=[multiple_choice(), generate()], scorer=choice()), "inspect_evals/mcq"
    )
    assert suite.task["prompt"] == "{input}\n\n{choices}"
    assert suite.cases[0]["choices"] == "A) 4\nB) 7"
    assert suite.task["grader"] == {"type": "choice"}
    assert "letter" in suite.task["answer_format"].lower()


def test_metadata_becomes_tags_and_a_metadata_field():
    samples = [Sample(input="q", target="a", id="x", metadata={"split": "val", "n": 3, "obj": {"k": [1]}})]
    suite = map_task(make_task(dataset=samples), "inspect_evals/meta")
    case = suite.cases[0]
    assert case["tags"] == ["split=val", "n=3"]
    assert case["metadata"] == {"obj": {"k": [1]}}


def test_multi_message_inputs_are_flattened():
    from inspect_ai.model import ChatMessageSystem, ChatMessageUser

    samples = [Sample(input=[ChatMessageSystem(content="Be brief."), ChatMessageUser(content="Hi?")], target="x")]
    suite = map_task(make_task(dataset=samples), "inspect_evals/chat")
    assert suite.cases[0]["input"] == "system: Be brief.\n\nHi?"
    assert any("flattened" in line for line in suite.not_represented)


@pytest.mark.parametrize(
    ("scorer", "expected"),
    [
        (exact(), {"type": "exact"}),
        (includes(), {"type": "contains", "ignore_case": True}),
        (choice(), {"type": "choice"}),
        (match(), {"type": "regex", "pattern": r"{expected}\s*$", "flags": ["ignorecase"]}),
        (match(location="any"), {"type": "contains", "ignore_case": True}),
        (match(location="exact"), {"type": "exact", "normalize": ["case", "whitespace"]}),
    ],
)
def test_scorer_mapping(scorer, expected):
    suite = map_task(make_task(scorer=scorer), "inspect_evals/s")
    assert suite.task["grader"] == expected


def test_model_graded_scorer_needs_a_profile_then_becomes_a_judge():
    with pytest.raises(InspectImportError, match="model profile"):
        map_task(make_task(scorer=model_graded_qa()), "inspect_evals/j")
    suite = map_task(make_task(scorer=model_graded_qa()), "inspect_evals/j", profile="fake")
    assert suite.task["grader"]["type"] == "judge"
    assert suite.task["grader"]["profile"] == "fake"
    assert "rubric.md" in suite.files()


def test_unknown_scorer_is_refused():
    from inspect_ai.scorer import Score, scorer

    @scorer(metrics=[])
    def mine():
        async def score(state, target):
            return Score(value=1)

        return score

    with pytest.raises(InspectImportError, match="cannot be imported"):
        map_task(make_task(scorer=mine()), "inspect_evals/u")


def test_agentic_solver_is_refused_and_prompt_solver_is_listed():
    with pytest.raises(InspectImportError, match="solver"):
        map_task(make_task(solver=human_agent()), "inspect_evals/a")
    suite = map_task(make_task(solver=prompt_template("Answer: {prompt}")), "inspect_evals/p")
    assert any("prompt_template" in line for line in suite.not_represented)


def test_list_targets_need_first_target():
    samples = [Sample(input="q", target=["4", "four"], id="t")]
    with pytest.raises(InspectImportError, match="first-target"):
        map_task(make_task(dataset=samples), "inspect_evals/t")
    suite = map_task(make_task(dataset=samples), "inspect_evals/t", first_target=True)
    assert suite.cases[0]["expected"] == "4"
    assert any("first of 2 targets" in line for line in suite.not_represented)


def test_limit_keeps_the_first_cases():
    suite = map_task(make_task(), "inspect_evals/l", limit=1)
    assert [c["id"] for c in suite.cases] == ["s1"]
    assert any("--limit" in line for line in suite.not_represented)


def test_sandbox_and_epochs_are_recorded_not_dropped():
    suite = map_task(
        make_task(dataset=[Sample(input="q", target="a")], sandbox=("docker", "compose.yaml"), epochs=2),
        "inspect_evals/sb",
    )
    assert suite.task["source"]["sandbox"] == "docker compose.yaml"
    assert any("sandbox" in line for line in suite.not_represented)
    assert any(line.startswith("epochs=") for line in suite.not_represented)


def test_duplicate_sample_ids_are_made_unique():
    samples = [Sample(input="a", target="x", id="same"), Sample(input="b", target="y", id="same")]
    suite = map_task(make_task(dataset=samples), "inspect_evals/dup")
    assert [c["id"] for c in suite.cases] == ["same", "same-2"]


# --- the CLI ---


def test_import_inspect_writes_and_lints(proj, capsys, monkeypatch):
    monkeypatch.setattr("maef_api.inspect_import.load_inspect_tasks", lambda ref: [make_task()])
    code, out, err = run(capsys, "import", "--inspect", "inspect_evals/arithmetic")
    assert code == 0, out + err
    directory = proj / "tasks/arithmetic"
    assert (directory / "task.yaml").exists() and (directory / "cases.jsonl").exists()
    assert "mapped: scorer: exact -> exact" in out
    assert "not represented: dataset revision" in out
    code, out, _ = run(capsys, "lint", "arithmetic")
    assert code == 0, out
    assert "source:" in out


def test_import_inspect_takes_an_id_and_refuses_csv_options(proj, capsys, monkeypatch):
    monkeypatch.setattr("maef_api.inspect_import.load_inspect_tasks", lambda ref: [make_task()])
    code, _out, err = run(capsys, "import", "my-suite", "--inspect", "inspect_evals/arithmetic")
    assert code == 0, err
    assert (proj / "tasks/my-suite/task.yaml").exists()
    code, _out, err = run(capsys, "import", "--inspect", "inspect_evals/arithmetic", "--input", "question")
    assert code == 1 and "--inspect does not take" in err
    code, _out, err = run(capsys, "import", "my-suite", "--inspect", "inspect_evals/arithmetic")
    assert code == 1 and "already exists" in err


def test_import_without_inspect_keeps_the_csv_usage(proj, capsys):
    code, _out, err = run(capsys, "import", "quiz")
    assert code == 1 and "usage:" in err
