import copier
import pytest
import yaml
from support.copier_templates import (
    collect_parent_answers,
    create_copier_template,
    resolve_child_answers,
)
from support.git_repositories import commit_files, create_tag, git

from scaf_cli import copier_compat
from scaf_cli.answers import (
    evaluate_answer_mapping,
    mapped_secret_questions,
    storable_answers,
)
from scaf_cli.candidate import ParentLocator, resolve_compose_parent
from scaf_cli.copier_compat import Copier81Compatibility, DeferredTask
from scaf_cli.copier_questions import child_questions, parent_questions
from scaf_cli.errors import ScafAnswerError, ScafTemplateError, ScafValidationError
from scaf_cli.sources import ResolutionWorkspace


@pytest.fixture
def trusted_extension(tmp_path, monkeypatch):
    (tmp_path / "scaf_test_answer_extension.py").write_text(
        "from jinja2.ext import Extension\n"
        "class AnswerExtension(Extension):\n"
        "    def __init__(self, environment):\n"
        "        super().__init__(environment)\n"
        "        environment.filters['add_prefix'] = lambda s: 'prefix-' + s\n"
        "        environment.filters['as_set'] = set\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    return "scaf_test_answer_extension.AnswerExtension"


def fail_if_prompted(*args, **kwargs):
    pytest.fail("non-interactive answer collection must not prompt")


def test_parent_questions_are_prompted_in_declared_order(
    copier_parent_template, monkeypatch
):
    parent = copier_parent_template({"zeta": "first", "alpha": "{{ zeta }}-second"})
    asked = []

    def answer_prompt(structures, *, answers):
        question = structures[0]["name"]
        asked.append(question)
        return {question: answers[question]}

    monkeypatch.setattr(copier_compat, "unsafe_prompt", answer_prompt)
    assert collect_parent_answers(parent, {}, False, True, False) == {
        "zeta": "first",
        "alpha": "first-second",
    }
    assert asked == ["zeta", "alpha"]


def test_parent_answers_file_values_are_parsed(
    copier_parent_template, tmp_path, monkeypatch
):
    path = tmp_path / "answers.yml"
    path.write_text('count: "2"\n', encoding="utf-8")
    parent = copier_parent_template({"count": {"type": "int", "choices": [2, 4]}})
    monkeypatch.setattr(copier_compat, "unsafe_prompt", fail_if_prompted)
    assert collect_parent_answers(
        parent, yaml.safe_load(path.read_text()), False, True, False
    ) == {"count": 2}


@pytest.mark.parametrize("value", ["3", "4", "invalid"])
def test_parent_rejects_invalid_supplied_answer(copier_parent_template, value):
    parent = copier_parent_template(
        {
            "count": {
                "type": "int",
                "choices": [2, 4],
                "validator": "{% if count > 2 %}Too big{% endif %}",
            },
        }
    )
    with pytest.raises(ScafAnswerError, match="Parent.*count"):
        collect_parent_answers(parent, {"count": value}, True, False, False)


def test_parent_defaults_do_not_prompt(copier_parent_template, monkeypatch):
    parent = copier_parent_template({"count": {"type": "int", "default": "2"}})
    monkeypatch.setattr(copier_compat, "unsafe_prompt", fail_if_prompted)
    assert collect_parent_answers(parent, {}, True, True, False) == {"count": 2}


def test_parent_uses_resolved_commit(tmp_path, isolate_git_config):
    repo = create_copier_template(
        tmp_path / "repo",
        {"_subdirectory": "template", "value": "tagged"},
        {"scaf.yaml": "dependencies: []"},
    )
    create_tag(repo, "1.0.0", git(repo, "rev-parse", "HEAD"))
    commit = commit_files(
        repo,
        {"copier.yaml": "_subdirectory: template\nvalue: from-head\n"},
        "Change answer",
    )
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        parent = resolve_compose_parent(
            workspace, ParentLocator.parse(str(repo)), commit, tmp_path
        )
        assert collect_parent_answers(parent, {}, True, False, False) == {
            "value": "from-head"
        }


def test_child_uses_mapping_then_active_defaults_without_prompting(
    copier_template, monkeypatch
):
    child = copier_template(
        {
            "override": "original",
            "fallback": "default",
            "inactive": {"type": "str", "when": False},
            "hidden_default": {"default": "hidden", "when": False},
        }
    )
    monkeypatch.setattr(copier_compat, "unsafe_prompt", fail_if_prompted)
    assert resolve_child_answers(
        "python", child, {"override": "mapped", "inactive": "hidden"}
    ) == {
        "override": "mapped",
        "fallback": "default",
    }


@pytest.mark.parametrize("collect_child", [False, True], ids=["parent", "child"])
def test_question_defaults_and_when_use_trusted_extensions(
    copier_template, copier_parent_template, trusted_extension, collect_child
):
    make_template = copier_template if collect_child else copier_parent_template
    source = make_template(
        {
            "_jinja_extensions": [trusted_extension],
            "name": {
                "type": "str",
                "default": "{{ 'test' | add_prefix }}",
                "when": "{{ ('test' | add_prefix) == 'prefix-test' }}",
            },
            "hidden": {"type": "str", "when": "{{ ('test' | add_prefix) == 'no' }}"},
        }
    )
    if collect_child:
        answers = resolve_child_answers("python", source, {})
    else:
        answers = collect_parent_answers(source, {}, True, False, False)
    assert answers == {"name": "prefix-test"}


def test_child_reports_required_question(copier_template):
    child = copier_template({"required": {"type": "str"}})
    with pytest.raises(ScafAnswerError, match="python.*required"):
        resolve_child_answers("python", child, {})


def test_child_reports_question_with_invalid_mapped_choice(copier_template):
    child = copier_template({"choice": {"type": "str", "choices": ["valid"]}})
    with pytest.raises(ScafAnswerError, match="python.*choice"):
        resolve_child_answers("python", child, {"choice": "invalid"})


def test_child_reports_unknown_question(copier_template):
    child = copier_template({"known": "default"})
    with pytest.raises(ScafValidationError, match="python.*unknown"):
        resolve_child_answers("python", child, {"unknown": "value"})


@pytest.fixture
def mapped_parent(copier_parent_template, trusted_extension):
    parent = copier_parent_template(
        {
            "_jinja_extensions": [trusted_extension],
            "python_version": "3.10",
            "string_flag": "False",
            "string_list": "[1]",
            "project_name": "some_name",
            "features": ["docs", "lint"],
            "items": [1, 2],
        }
    )
    with parent_questions(
        parent.source, {}, True, False, False, declarations=parent.config
    ) as questions:
        yield questions


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("3.12", "3.12"),
        ("False", "False"),
        ("[1]", "[1]"),
        ("{{ true }}", True),
        ("{{ 12 }}", 12),
        ("{{ ['a'] }}", ["a"]),
        ("{{ {'x': 1} }}", {"x": 1}),
        ("{{ python_version }}", "3.10"),
        ("{{ string_flag }}", "False"),
        ("{{ string_list }}", "[1]"),
        ("{{- python_version -}}", "3.10"),
        ("{{ items | length }}", 2),
        ("python={{ python_version }}", "python=3.10"),
        ("{{ python_version }}{# note #}", "3.10"),
        ("{{ false }}{# note #}", "False"),
        ("{{ 2 }}\n", "2\n"),
        ("{{- 2 -}} ", "2"),
        ("{{ project_name | regex_replace('_', '-') }}", "some-name"),
        ("{{ project_name | add_prefix }}", "prefix-some_name"),
        ("{{ pathjoin('a', 'b') }}", "a/b"),
    ],
)
def test_mapping_preserves_exact_expression_types(mapped_parent, value, expected):
    result = evaluate_answer_mapping(
        "python", {"option": value}, mapped_parent.answers, mapped_parent.environment
    ).values["option"]
    assert type(result) is type(expected)
    assert result == expected


def test_mapping_uses_parent_variable_delimiters(copier_parent_template):
    parent = copier_parent_template(
        {
            "_envops": {"variable_start_string": "[[", "variable_end_string": "]]"},
            "enabled": True,
        }
    )
    with parent_questions(
        parent.source, {}, True, False, False, declarations=parent.config
    ) as questions:
        mapped = evaluate_answer_mapping(
            "python",
            {"option": "[[ enabled ]]"},
            questions.answers,
            questions.environment,
        )
        assert mapped.values == {"option": True}
        assert mapped.typed_names == {"option"}


def test_mapping_materializes_lazy_lists(mapped_parent):
    mapping = {
        "features": "{{ features | select('ne', 'docs') }}",
        "numbers": "{{ range(2) }}",
    }
    result = evaluate_answer_mapping(
        "python", mapping, mapped_parent.answers, mapped_parent.environment
    ).values
    for _ in range(2):
        assert list(result["features"]) == ["lint"]
        assert list(result["numbers"]) == [0, 1]
    assert yaml.safe_load(yaml.safe_dump(result)) == {
        "features": ["lint"],
        "numbers": [0, 1],
    }


@pytest.mark.parametrize(
    "value",
    [
        "{{ scaf.children.other.text }}",
        "{{ unknown_variable }}",
        "{{ items | as_set }}",
        "{{ items | select('missing_test') }}",
        "{{ items | map('missing_filter') }}",
        "{{ project_name | misspelled_filter }}",
        "{% if project_name is misspelled_test %}x{% endif %}",
        "{{ project_name",
        "{{ python_version + 1 }}",
        "{{ project_name.missing }}",
    ],
)
def test_mapping_errors_name_child_and_key(mapped_parent, value):
    with pytest.raises(ScafAnswerError, match="python.*option") as error:
        evaluate_answer_mapping(
            "python",
            {"option": value},
            mapped_parent.answers,
            mapped_parent.environment,
        )
    assert "Traceback" not in str(error.value)


def test_version_guard_runs_before_worker_calls(copier_parent_template, monkeypatch):
    parent = copier_parent_template({"name": "default"})
    monkeypatch.setattr(copier, "__version__", "8.2.0")
    monkeypatch.setattr(copier.Worker, "__enter__", fail_if_prompted)
    with pytest.raises(ScafTemplateError, match=r"8\.1\.0.*8\.2\.0"):
        collect_parent_answers(parent, {}, True, False, False)


def test_parent_ctrl_c_becomes_template_error(copier_parent_template, monkeypatch):
    parent = copier_parent_template({"name": "default"})

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(copier_compat, "unsafe_prompt", interrupt)
    with pytest.raises(ScafTemplateError, match="Execution stopped by user") as error:
        collect_parent_answers(parent, {}, False, True, False)
    assert "Traceback" not in str(error.value)


@pytest.mark.parametrize(
    "config",
    [
        {"_min_copier_version": "99.0.0"},
        {"_jinja_extensions": ["scaf_nonexistent_extension_for_testing.Extension"]},
    ],
)
def test_parent_load_failures_become_template_errors(copier_parent_template, config):
    parent = copier_parent_template({**config, "name": "default"})
    with pytest.raises(ScafTemplateError) as error:
        collect_parent_answers(parent, {}, True, False, False)
    assert "Traceback" not in str(error.value)


def test_storage_drops_template_secrets_and_mapped_parent_secrets(
    copier_template, copier_parent_template
):
    parent = copier_parent_template(
        {
            "_secret_questions": ["range"],
            "token": {"secret": True, "default": "token-value"},
            "range": "legacy-value",
            "visible": "ordinary",
        },
        name="parent",
    )
    child = copier_template(
        {
            "own": {"secret": True, "default": "child-value"},
            "derived": "default",
            "legacy": "default",
            "visible": "default",
        },
        name="child",
    )
    mapping = {
        "derived": "x:{{ token }}",
        "legacy": "{{ range }}",
        "visible": "{{ visible }}",
    }
    with parent_questions(
        parent.source, {}, True, False, False, declarations=parent.config
    ) as questions:
        assert questions.answers == {
            "token": "token-value",
            "range": "legacy-value",
            "visible": "ordinary",
        }
        assert storable_answers(questions.answers, questions.secret_questions) == {
            "visible": "ordinary"
        }
        mapped = evaluate_answer_mapping(
            "python", mapping, questions.answers, questions.environment
        )
        inherited = mapped_secret_questions(
            "python", mapping, questions.secret_questions, questions.environment
        )
        with child_questions(
            "python", child, mapped.values, typed_names=mapped.typed_names
        ) as resolved:
            assert resolved.answers == {
                "own": "child-value",
                "derived": "x:token-value",
                "legacy": "legacy-value",
                "visible": "ordinary",
            }
            assert storable_answers(
                resolved.answers, resolved.secret_questions | inherited
            ) == {"visible": "ordinary"}


def test_update_drops_obsolete_answers_and_uses_secret_default(
    copier_parent_template, monkeypatch
):
    parent = copier_parent_template(
        {
            "prefix": "fresh",
            "token": {"secret": True, "default": "{{ prefix }}-token"},
        }
    )
    monkeypatch.setattr(copier_compat, "unsafe_prompt", fail_if_prompted)
    assert collect_parent_answers(
        parent,
        {"prefix": "new", "token": "old", "removed": True},
        False,
        True,
        True,
        require_secret_defaults=True,
    ) == {"prefix": "new", "token": "new-token"}


def test_update_reports_secret_question_without_default(copier_parent_template):
    parent = copier_parent_template(
        {"_secret_questions": ["token"], "token": {"type": "str"}}
    )
    with pytest.raises(ScafAnswerError, match="Parent.*token.*default"):
        collect_parent_answers(
            parent, {}, False, True, False, require_secret_defaults=True
        )


def test_update_ignores_non_template_defaults_for_secrets(copier_template, tmp_path):
    source = copier_template({"token": {"secret": True, "default": "template-token"}})
    adapter = Copier81Compatibility()
    with (
        adapter.translate_errors(),
        copier.Worker(
            src_path=str(source.root),
            vcs_ref=source.commit,
            dst_path=tmp_path / "stage",
            user_defaults={"token": "override"},
            unsafe=True,
        ) as worker,
    ):
        assert adapter.collect_answers(worker, require_secret_defaults=True) == {
            "token": "template-token"
        }


def test_finalize_tasks_renders_without_executing(copier_template, tmp_path):
    source = copier_template(
        {
            "name": "world",
            "_tasks": ["echo {{ name }} > executed", ["echo", "{{ name }}", "7"]],
        }
    )
    adapter = Copier81Compatibility()
    stage = tmp_path / "stage"
    with (
        adapter.translate_errors(),
        copier.Worker(
            src_path=str(source.root),
            vcs_ref=source.commit,
            dst_path=stage,
            defaults=True,
            unsafe=True,
        ) as worker,
    ):
        adapter.collect_answers(worker)
        assert adapter.finalize_tasks(worker) == (
            DeferredTask(
                "echo world > executed", {"STAGE": "task"}, "echo {{ name }} > executed"
            ),
            DeferredTask(
                ("echo", "world", "7"), {"STAGE": "task"}, ("echo", "{{ name }}", "7")
            ),
        )
    assert not stage.exists()


@pytest.mark.parametrize(
    ("expression", "files", "expected"),
    [
        (
            "{% include 'included.jinja' %}",
            {"included.jinja": "{{ token }}"},
            "secret-value",
        ),
        (
            "{% import 'macros.jinja' as tools with context %}{{ tools.show() }}",
            {"macros.jinja": "{% macro show() %}{{ token }}{% endmacro %}"},
            "secret-value",
        ),
        (
            "{% from 'macros.jinja' import show with context %}{{ show() }}",
            {"macros.jinja": "{% macro show() %}{{ token }}{% endmacro %}"},
            "secret-value",
        ),
        ("{% extends 'base.jinja' %}", {"base.jinja": "{{ token }}"}, "secret-value"),
    ],
    ids=["include", "import", "from-import", "extends"],
)
def test_template_loading_mapping_is_not_stored_with_parent_secrets(
    copier_parent_template, expression, files, expected
):
    parent = copier_parent_template(
        {"token": {"secret": True, "default": "secret-value"}}, files
    )
    mapping = {"derived": expression, "visible": "ordinary"}
    with parent_questions(
        parent.source, {}, True, False, False, declarations=parent.config
    ) as questions:
        answers = evaluate_answer_mapping(
            "python", mapping, questions.answers, questions.environment
        ).values
        inherited = mapped_secret_questions(
            "python", mapping, questions.secret_questions, questions.environment
        )
        assert answers == {"derived": expected, "visible": "ordinary"}
        assert storable_answers(answers, inherited) == {"visible": "ordinary"}
        assert not mapped_secret_questions(
            "python", mapping, frozenset(), questions.environment
        )


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("#% if enabled\nselected\n#% endif", "selected\n"),
        ("name  ## private note", "name"),
        ("name #% literal\r\n", "name #% literal\r\n"),
    ],
    ids=["line-statement", "line-comment", "literal-prefix"],
)
def test_mapping_recognizes_configured_line_syntax(
    copier_parent_template, expression, expected
):
    parent = copier_parent_template(
        {
            "_envops": {"line_statement_prefix": "#%", "line_comment_prefix": "##"},
            "enabled": True,
        }
    )
    with parent_questions(
        parent.source, {}, True, False, False, declarations=parent.config
    ) as questions:
        mapped = evaluate_answer_mapping(
            "python", {"value": expression}, questions.answers, questions.environment
        )
        assert mapped.values == {"value": expected}
        assert not mapped.typed_names


def test_child_validator_checks_supplied_json_string(copier_template):
    child = copier_template(
        {
            "setting": {
                "type": "json",
                "validator": "{% if setting == 'blocked' %}Blocked value{% endif %}",
            }
        }
    )
    assert resolve_child_answers("python", child, {"setting": '"allowed"'}) == {
        "setting": "allowed"
    }
    with pytest.raises(ScafAnswerError, match="python.*setting.*Blocked value"):
        resolve_child_answers("python", child, {"setting": '"blocked"'})


@pytest.mark.parametrize("field", ["default", "when"])
@pytest.mark.parametrize("owner", ["Parent", "Child 'python'"])
def test_question_jinja_error_reports_safe_owner_and_question(
    copier_template, copier_parent_template, field, owner
):
    make_template = copier_parent_template if owner == "Parent" else copier_template
    source = make_template(
        {
            "setting": {
                "type": "str",
                field: "{{ 'text' | misspelled_filter }}",
            }
        }
    )
    with pytest.raises(ScafAnswerError, match=rf"{owner}.*setting.*invalid answer"):
        if owner == "Parent":
            collect_parent_answers(source, {}, True, False, False)
        else:
            resolve_child_answers("python", source, {})
