from datetime import date, datetime, timezone

import pytest
import yaml
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files
from support.transaction_projects import load_project_state, snapshot
from support.update_projects import create_project, fail_if_called, make_parent

from scaf_cli.cli import main

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
    ),
    pytest.mark.usefixtures("update_scratch"),
]


def test_yaml_answer_scalars_round_trip_through_create_status_and_update(
    tmp_path, monkeypatch, capsys
):
    settings = {
        200: "ok",
        "released": date(2026, 8, 19),
        "published": datetime(2026, 8, 19, 12, tzinfo=timezone.utc),
        "payload": b"123",
    }
    render = "{{ settings[200] }} {{ settings.released }} {{ settings.payload[0] }}"
    rendered = "ok 2026-08-19 49"
    child = create_copier_template(
        tmp_path / "child",
        {"settings": {"type": "yaml"}},
        {"child.txt.jinja": render},
    )
    config = {"settings": {"type": "yaml", "default": settings}}
    parent = make_parent(
        tmp_path / "parent",
        files={"parent.txt.jinja": "create: " + render},
        config=config,
        manifest={
            "dependencies": [
                {
                    "name": "child",
                    "repo": str(child),
                    "answers": {"settings": "{{ settings }}"},
                }
            ]
        },
    )
    project = create_project(parent, monkeypatch)
    expected = {"settings": settings}

    def assert_project(phase):
        assert (project / "parent.txt").read_text() == f"{phase}: {rendered}"
        assert (project / "child.txt").read_text() == rendered
        assert load_project_state(project).answers == {
            "parent": expected,
            "child": expected,
        }
        capsys.readouterr()
        assert main(["status"]) == 0
        assert capsys.readouterr().out.endswith(
            "Local changes (potential update conflicts):\n  (none)\n"
        )

    assert_project("create")
    config["settings"]["default"] = {200: "new default"}
    commit_files(
        parent,
        {
            "copier.yaml": yaml.safe_dump({"_subdirectory": "template", **config}),
            "template/parent.txt.jinja": "update: " + render,
        },
        "Change the YAML default and parent output",
    )
    assert main(["update"]) == 0
    assert_project("update")


def test_create_status_unchanged_update_status_with_yaml_date_mapping(
    tmp_path, monkeypatch, capsys
):
    child = create_copier_template(
        tmp_path / "child",
        {"release": {"type": "str"}},
        {"date.txt.jinja": "{{ release }}"},
    )
    parent = make_parent(
        tmp_path / "parent",
        manifest={
            "dependencies": [
                {
                    "name": "child",
                    "repo": str(child),
                    "answers": {"release": date(2026, 8, 19)},
                }
            ]
        },
    )
    project = create_project(parent, monkeypatch)
    assert (project / "date.txt").read_text() == "2026-08-19"
    assert yaml.safe_load((project / ".scaf/manifest.yml").read_text())["dependencies"][
        0
    ]["answers"]["release"] == date(2026, 8, 19)
    capsys.readouterr()
    assert main(["status"]) == 0
    before = capsys.readouterr()
    assert not before.err and "Managed files by owner:" in before.out
    assert main(["update"]) == 0
    assert not capsys.readouterr().err
    assert main(["status"]) == 0
    assert capsys.readouterr() == before
    assert (project / "date.txt").read_text() == "2026-08-19"


def test_update_reuses_parent_answers_and_defaults_without_prompting(
    tmp_path, monkeypatch
):
    parent = make_parent(
        tmp_path / "parent",
        config={
            "label": "old default",
            "obsolete": "remove",
            "token": {"type": "str", "secret": True},
        },
        files={"answer.jinja": "{{ label }}"},
    )
    answers = tmp_path / "answers.yml"
    answers.write_text("label: chosen\ntoken: never-stored\n")
    project = create_project(parent, monkeypatch, "--answers-file", str(answers))
    assert load_project_state(project).answers["parent"] == {
        "label": "chosen",
        "obsolete": "remove",
    }
    commit_files(
        parent,
        {
            "copier.yaml": yaml.safe_dump(
                {
                    "_subdirectory": "template",
                    "label": "new default",
                    "extra": "new answer",
                    "token": {
                        "type": "str",
                        "secret": True,
                        "default": "secret default",
                    },
                }
            ),
            "template/answer.jinja": "{{ label }}, {{ extra }}, {{ token }}",
        },
        "Remove a question and add defaults",
    )
    monkeypatch.setattr("scaf_cli.copier_compat.unsafe_prompt", fail_if_called)

    assert main(["update"]) == 0
    assert (project / "answer").read_text() == "chosen, new answer, secret default"
    assert load_project_state(project).answers == {
        "parent": {"label": "chosen", "extra": "new answer"}
    }


@pytest.mark.parametrize(
    ("kind", "raw", "decoded"),
    [
        ("str", "true", "true"),
        ("str", '{"looks": "like JSON"}', '{"looks": "like JSON"}'),
        ("yaml", "'true'", "true"),
        ("json", '"a JSON string"', "a JSON string"),
        ("json", '{"list": [1, true]}', {"list": [1, True]}),
        ("yaml", "[one, {two: 2}]", ["one", {"two": 2}]),
    ],
)
def test_stored_answers_round_trip_without_reparsing(
    tmp_path, monkeypatch, kind, raw, decoded
):
    parent = make_parent(
        tmp_path / "parent",
        config={"value": {"type": kind}},
        files={"answer.jinja": "{{ value | tojson }}"},
    )
    answers = tmp_path / "answers.yml"
    answers.write_text(yaml.safe_dump({"value": raw}))
    project = create_project(parent, monkeypatch, "--answers-file", str(answers))
    assert load_project_state(project).answers["parent"] == {"value": decoded}
    previous_render = (project / "answer").read_text()
    commit_files(
        parent,
        {"template/answer.jinja": "new: {{ value | tojson }}"},
        "Change the render",
    )

    assert main(["update"]) == 0
    assert load_project_state(project).answers["parent"] == {"value": decoded}
    assert (project / "answer").read_text() == "new: " + previous_render


@pytest.mark.parametrize(
    ("kind", "candidate"),
    [
        ("str", {"type": "bool"}),
        ("int", {"type": "str"}),
        ("yaml", {"type": "yaml", "choices": ["true"]}),
        (
            "yaml",
            {"type": "yaml", "validator": "{{ 'Reject strings' if value is string }}"},
        ),
    ],
    ids=["str-to-bool", "int-to-str", "choices", "validator"],
)
def test_update_revalidates_stored_values_without_coercion(
    tmp_path, monkeypatch, capsys, kind, candidate
):
    parent = make_parent(tmp_path / "parent", config={"value": {"type": kind}})
    answers = tmp_path / "answers.yml"
    raw = {"str": "true", "int": "1", "yaml": "'true'"}[kind]
    answers.write_text(yaml.safe_dump({"value": raw}))
    project = create_project(parent, monkeypatch, "--answers-file", str(answers))
    commit_files(
        parent,
        {
            "copier.yaml": yaml.safe_dump(
                {"_subdirectory": "template", "value": candidate}
            )
        },
        "Tighten validation",
    )
    before = snapshot(project)

    assert main(["update"]) == 2
    assert (
        "ScafAnswerError: Parent answer 'value': invalid answer"
        in capsys.readouterr().err
    )
    assert snapshot(project) == before


def test_update_ignores_new_inactive_secret_without_default(tmp_path, monkeypatch):
    parent = make_parent(tmp_path / "parent", files={"file": "before"})
    project = create_project(parent, monkeypatch)
    commit_files(
        parent,
        {
            "copier.yaml": yaml.safe_dump(
                {
                    "_subdirectory": "template",
                    "token": {"type": "str", "secret": True, "when": False},
                }
            ),
            "template/file": "after",
        },
        "Add an inactive secret",
    )

    assert main(["update"]) == 0
    assert (project / "file").read_text() == "after"
    assert load_project_state(project).answers["parent"] == {}


@pytest.mark.parametrize("secret", [False, True], ids=["ordinary", "secret"])
def test_update_fails_for_required_question_without_a_value(
    tmp_path, monkeypatch, capsys, secret
):
    parent = make_parent(tmp_path / "parent", files={"file": "before"})
    project = create_project(parent, monkeypatch)
    commit_files(
        parent,
        {
            "copier.yaml": yaml.safe_dump(
                {
                    "_subdirectory": "template",
                    "required_input": {"type": "str", "secret": secret},
                }
            ),
            "template/file": "after",
        },
        "Add a required question",
    )
    before = snapshot(project)
    monkeypatch.setattr("scaf_cli.copier_compat.unsafe_prompt", fail_if_called)

    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert "ScafAnswerError:" in error and "required_input" in error
    assert snapshot(project) == before
