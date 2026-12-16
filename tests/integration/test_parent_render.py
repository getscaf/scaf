import os
import shlex
import signal
import sys
import sysconfig

import pytest
import yaml
from support.copier_templates import create_copier_template
from support.git_repositories import git

from scaf_cli.candidate import require_parent_config
from scaf_cli.copier_compat import DeferredTask
from scaf_cli.copier_render import render_child, render_parent
from scaf_cli.errors import ScafTemplateError, ScafValidationError
from scaf_cli.manifest import DependencySpec
from scaf_cli.parent_context import build_parent_context
from scaf_cli.parent_tasks import run_parent_tasks
from scaf_cli.paths import RootGlob
from scaf_cli.sources import ResolutionWorkspace

pytestmark = pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
)


@pytest.fixture
def parent_template(copier_template):
    def make(config, files):
        return copier_template(
            {"_subdirectory": "template", **config},
            {"scaf.yaml": "dependencies: []", **files},
            name="parent",
        )

    return make


def render(source, answers=None, context=None, *, finalize_tasks=False):
    return render_parent(
        source,
        answers or {},
        context or {"scaf": {}},
        "my-app",
        declarations=require_parent_config(source.root),
        finalize_tasks=finalize_tasks,
    )


def test_parent_renders_only_template_with_final_folder_name_and_flat_answers(
    parent_template,
):
    source = parent_template(
        {"label": {"type": "json"}},
        {
            "template/README.md.jinja": "{{ _folder_name }} {{ label | to_json }} {{ scaf.compose.required_paths[0] }}"
        },
    )
    result = render(
        source, {"label": "1"}, {"scaf": {"compose": {"required_paths": ["README.md"]}}}
    )
    assert list(result.files) == ["README.md"]
    assert result.files["README.md"].text == 'my-app "1" README.md'
    assert result.deferred_tasks == ()


def test_parent_copy_root_stays_literal_under_custom_jinja_delimiters(parent_template):
    source = parent_template(
        {"_envops": {"comment_start_string": "tem", "comment_end_string": "plate"}},
        {
            "secret.txt": "outside template",
            "template/README.md.jinja": "{{ _folder_name }}",
        },
    )
    result = render(source)
    assert list(result.files) == ["README.md"]
    assert result.files["README.md"].text == "my-app"


@pytest.mark.parametrize("expression", ["text['items']", "text.items"])
def test_parent_context_dict_methods_do_not_mask_missing_text_keys(
    parent_template, expression
):
    source = parent_template(
        {}, {"template/file.jinja": "{{ scaf.children.python." + expression + " }}"}
    )
    with pytest.raises(
        ScafTemplateError, match=r"template/file\.jinja.*UndefinedError"
    ):
        render(source, context={"scaf": {"children": {"python": {"text": {}}}}})


def test_parent_context_file_named_items_is_readable(parent_template, copier_template):
    child = copier_template({}, {"items": "actual file"})
    spec = DependencySpec(
        name="python",
        repo=child.locator,
        ref=None,
        answers={},
        exclude=(),
        suppress=(),
        context=(RootGlob.parse("items", "context"),),
    )
    context = build_parent_context(
        [render_child("python", child, spec, {}, "my-app")], []
    )
    source = parent_template(
        {},
        {
            "template/file.jinja": "{{ scaf.children.python.text['items'] }} / {{ scaf.children.python.text.items }}"
        },
    )
    result = render(source, context=context)
    assert result.files["file"].text == "actual file / actual file"


def test_parent_context_round_trips_through_safe_yaml(parent_template):
    source = parent_template(
        {}, {"template/context.yml.jinja": "{{ scaf | to_nice_yaml }}"}
    )
    scaf = {
        "children": {"python": {"paths": ["items"], "text": {"items": "content"}}},
        "compose": {"required_paths": []},
    }
    result = render(source, context={"scaf": scaf})
    assert yaml.safe_load(result.files["context.yml"].text) == scaf


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"_answers_file": "native-answers.yml"},
        {
            "_envops": {
                "comment_start_string": "scaf-",
                "comment_end_string": "-answers.",
            }
        },
    ],
)
def test_parent_omits_copier_answers_output(parent_template, config):
    source = parent_template(
        {"label": "default", **config},
        {
            "template/{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers | to_json }}",
            "template/README.md.jinja": "{{ label }}",
        },
    )
    result = render(source, {"label": "supplied"})
    assert list(result.files) == ["README.md"]
    assert result.files["README.md"].text == "supplied"


@pytest.mark.parametrize("config", [{}, {"_subdirectory": "other"}])
def test_parent_requires_literal_template_subdirectory(copier_template, config):
    source = copier_template(config, {"template/file.jinja": "{{ undefined }}"})
    with pytest.raises(ScafValidationError, match="_subdirectory.*template"):
        render_parent(source, {}, {"scaf": {}}, "my-app", declarations=config)


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("scaf.children.python.text['missing.md']", "UndefinedError"),
        ("content | section('## Build')", "Heading was not found"),
        ("content | lines_matching('[')", "regular expression"),
    ],
)
def test_parent_template_errors_include_path_and_line(
    parent_template, expression, message
):
    source = parent_template(
        {"content": "# Example"},
        {"template/README.md.jinja": "# Readme\n{{ " + expression + " }}\n"},
    )
    with pytest.raises(
        ScafTemplateError, match=r"template/README\.md\.jinja.*line 2"
    ) as error:
        render(
            source,
            {"content": "# Example"},
            {"scaf": {"children": {"python": {"text": {}}}}},
        )
    assert message in str(error.value)


@pytest.mark.parametrize("suffix", [".tmpl", ".part.tmpl"])
def test_custom_suffix_preserves_static_files_and_renders_paths(
    parent_template, suffix
):
    source = parent_template(
        {"_templates_suffix": suffix, "label": "docs"},
        {
            "template/{{ label }}/README.md" + suffix: "{{ label }}",
            "template/notes.md.jinja": "{{ label }}",
        },
    )
    result = render(source, {"label": "docs"})
    assert {path: record.text for path, record in result.files.items()} == {
        "docs/README.md": "docs",
        "notes.md.jinja": "{{ label }}",
    }


@pytest.mark.parametrize(
    ("suffix", "binary_name"),
    [(".jinja", "logo.png"), (".jinja", "logo.png.jinja"), ("", "logo.png")],
)
def test_parent_binary_handling(tmp_path, isolate_git_config, suffix, binary_name):
    repo = create_copier_template(
        tmp_path / "source",
        {"_subdirectory": "template", "_templates_suffix": suffix},
        {
            "template/notes.md.jinja": "{{ _folder_name }}",
            "template/README.md": "{{ _folder_name }}",
        },
    )
    (repo / "template" / binary_name).write_bytes(b"\xff\x00\r\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add binary fixture")
    with ResolutionWorkspace(tmp_path / "checkout") as workspace:
        parent = workspace.resolve(str(repo), None, tmp_path)
        if binary_name.endswith(".jinja"):
            with pytest.raises(
                ScafTemplateError, match=r"template/logo\.png\.jinja.*UTF-8"
            ):
                render(parent)
            return
        result = render(parent)
    assert result.files["logo.png"].content == b"\xff\x00\r\n"
    assert result.files["logo.png"].kind == "binary"
    if suffix == "":
        assert result.files["README.md"].text == "my-app"
        assert result.files["notes.md.jinja"].text == "my-app"


@pytest.mark.parametrize("static", ["README.md", "{{ label }}"])
def test_static_and_templated_destinations_cannot_overlap(parent_template, static):
    source = parent_template(
        {"_templates_suffix": ".tmpl", "label": "README.md"},
        {f"template/{static}": "same", "template/README.md.tmpl": "same"},
    )
    with pytest.raises(ScafValidationError, match=r"README\.md"):
        render(source, {"label": "README.md"})


@pytest.mark.parametrize(
    ("suffix", "content", "executable"),
    [
        (".jinja", "same", True),
        (".jinja", "same", False),
        (".jinja", "different", True),
        ("", "same", True),
    ],
)
def test_parent_rejects_duplicate_file_claims(
    tmp_path, isolate_git_config, suffix, content, executable
):
    first, second = "{{ label }}" + suffix, "tool" + suffix
    repo = create_copier_template(
        tmp_path / "source",
        {"_subdirectory": "template", "_templates_suffix": suffix, "label": "tool"},
        {f"template/{first}": "same", f"template/{second}": content},
    )
    if executable:
        (repo / "template" / first).chmod(0o755)
        git(repo, "update-index", "--chmod=+x", f"template/{first}")
        git(repo, "commit", "-m", "Set first mode")
    with ResolutionWorkspace(tmp_path / "checkout") as workspace:
        parent = workspace.resolve(str(repo), None, tmp_path)
        with pytest.raises(
            ScafValidationError, match="render to the same path"
        ) as error:
            render(parent, {"label": "tool"})
    assert f"template/{first}" in str(error.value)
    assert f"template/{second}" in str(error.value)


def test_multiple_parent_directories_can_contribute_distinct_files(parent_template):
    source = parent_template(
        {"label": "docs"},
        {"template/{{ label }}/a.jinja": "first", "template/docs/b.jinja": "second"},
    )
    result = render(source, {"label": "docs"})
    assert {path: record.text for path, record in result.files.items()} == {
        "docs/a": "first",
        "docs/b": "second",
    }


def test_parent_rejects_regular_file_as_template_subdirectory(parent_template):
    source = parent_template({}, {"template": "not a directory"})
    with pytest.raises(ScafValidationError, match="Invalid template subdirectory"):
        render(source)


@pytest.mark.parametrize("kind", ["output", "source", "subdirectory"])
def test_parent_rejects_unsafe_symlinks(tmp_path, isolate_git_config, kind):
    repo = create_copier_template(
        tmp_path / "source",
        {"_subdirectory": "template", "_preserve_symlinks": True},
        {"template/target": "inside"},
    )
    link = repo / "template" / "link"
    target = "target"
    if kind == "source":
        outside = tmp_path / "outside"
        outside.touch()
        link, target = repo / "root-link", outside
    elif kind == "subdirectory":
        (repo / "template").rename(repo / "real")
        link, target = repo / "template", "real"
    link.symlink_to(target, target_is_directory=kind == "subdirectory")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add symlink fixture")
    with ResolutionWorkspace(tmp_path / "checkout") as workspace:
        parent = workspace.resolve(str(repo), None, tmp_path)
        with pytest.raises(ScafValidationError, match="link|subdirectory"):
            render(parent)


def test_tasks_render_with_extensions_and_run_only_in_staging(
    parent_template, tmp_path, monkeypatch
):
    (tmp_path / "scaf_parent_test_extension.py").write_text(
        "from pathlib import Path\n"
        "from jinja2 import pass_context\n"
        "from jinja2.ext import Extension\n"
        "@pass_context\n"
        "def decorate(context, value):\n"
        "    checkout = Path(context['_copier_conf']['src_path'])\n"
        "    return (checkout / 'prefix').read_text() + value\n"
        "class ParentExtension(Extension):\n"
        "    def __init__(self, environment):\n"
        "        super().__init__(environment)\n"
        "        environment.filters['decorate'] = decorate\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("SCAF_TASK_TEST", "inherited")
    source = parent_template(
        {
            "_jinja_extensions": ["scaf_parent_test_extension.ParentExtension"],
            "_tasks": [
                "printf '%s\\n' \"$PWD\" \"$STAGE\" '{{ _folder_name | decorate }}' > cwd.txt",
                [
                    sys.executable,
                    "-c",
                    "import os, sys; from pathlib import Path; Path('args.txt').write_text('\\n'.join([sys.argv[1], os.environ['SCAF_TASK_TEST'], os.environ['PATH']]))",
                    "{{ _folder_name | decorate }} $STAGE",
                ],
            ],
        },
        {"prefix": "ext-", "template/README.md.jinja": "{{ _folder_name | decorate }}"},
    )
    result = render(source, finalize_tasks=True)
    assert list(result.files) == ["README.md"]
    assert result.files["README.md"].text == "ext-my-app"
    shell_task, argv_task = result.deferred_tasks
    assert isinstance(shell_task.command, str) and "'ext-my-app'" in shell_task.command
    assert (
        isinstance(argv_task.command, tuple)
        and argv_task.command[-1] == "ext-my-app $STAGE"
    )
    assert shell_task.extra_env == argv_task.extra_env == {"STAGE": "task"}

    # Exercise the create-time runner at its staging boundary; create is wired later.
    staging = tmp_path / ".my-app.scaf-fixture"
    staging.mkdir()
    run_parent_tasks(result.deferred_tasks, staging)
    assert (staging / "cwd.txt").read_text().splitlines() == [
        str(staging),
        "task",
        "ext-my-app",
    ]
    argv, inherited, path = (staging / "args.txt").read_text().splitlines()
    assert (argv, inherited) == ("ext-my-app $STAGE", "inherited")
    assert path.split(os.pathsep)[0] == sysconfig.get_path("scripts")


@pytest.mark.parametrize(
    ("failing", "diagnostic"),
    [
        ("exit 7", "exit.*7"),
        ("kill -TERM $$", f"signal.*{signal.SIGTERM.value}"),
        (("missing-scaf-test-executable",), "missing-scaf-test-executable"),
        ((), "could not start.*ValueError"),
    ],
)
def test_task_failure_stops_later_commands(tmp_path, failing, diagnostic):
    following = f"{shlex.quote(sys.executable)} -c \"from pathlib import Path; Path('unexpected').touch()\""
    tasks = [DeferredTask(failing, {}, failing), DeferredTask(following, {}, following)]
    with pytest.raises(ScafTemplateError, match=diagnostic) as error:
        run_parent_tasks(tasks, tmp_path)
    assert repr(failing) in str(error.value)
    assert not (tmp_path / "unexpected").exists()
