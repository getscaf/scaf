import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml
from copier import Worker
from support.copier_templates import create_copier_template, resolve_child_answers
from support.git_repositories import git

from scaf_cli.cli import main
from scaf_cli.copier_compat import Copier81Compatibility
from scaf_cli.copier_render import render_child
from scaf_cli.errors import ScafAnswerError, ScafTemplateError, ScafValidationError
from scaf_cli.managed_paths import normalized_file_mode
from scaf_cli.manifest import DependencySpec
from scaf_cli.paths import RootGlob
from scaf_cli.sources import ResolutionWorkspace

# Copier 8.1 calls the old API in the resolved PathSpec release.
pytestmark = pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
)


def child_spec(source, *, exclude=(), suppress=(), context=()):
    return DependencySpec(
        name="child",
        repo=source.locator,
        ref=None,
        answers={},
        exclude=tuple(RootGlob.parse(pattern, "exclude") for pattern in exclude),
        suppress=tuple(RootGlob.parse(pattern, "suppress") for pattern in suppress),
        context=tuple(RootGlob.parse(pattern, "context") for pattern in context),
    )


def render(source, answers=None):
    return render_child("child", source, child_spec(source), answers or {}, "my-app")


@pytest.fixture
def extension(tmp_path, monkeypatch):
    module = tmp_path / "scaf_child_test_extension.py"
    module.write_text(
        "import os\n"
        "import socket\n"
        "from pathlib import Path\n"
        "from jinja2.ext import Extension\n"
        "def create_entry(kind, dst, target):\n"
        "    dst = Path(dst)\n"
        "    path = dst / 'unsafe'\n"
        "    if kind in ('file-symlink', 'directory-symlink'):\n"
        "        path.symlink_to(target, target_is_directory=kind == 'directory-symlink')\n"
        "    elif kind == 'fifo':\n"
        "        os.mkfifo(path)\n"
        "    elif kind == 'socket':\n"
        "        original = Path.cwd()\n"
        "        try:\n"
        "            os.chdir(dst)\n"
        "            with socket.socket(socket.AF_UNIX) as sock:\n"
        "                sock.bind('unsafe')\n"
        "        finally:\n"
        "            os.chdir(original)\n"
        "    return 'rendered'\n"
        "def explode(dst, marker):\n"
        "    Path(marker).write_text(str(dst))\n"
        "    raise RuntimeError('child filter failed')\n"
        "class ChildExtension(Extension):\n"
        "    def __init__(self, environment):\n"
        "        super().__init__(environment)\n"
        "        environment.filters['upper_child'] = lambda value: 'CHILD-' + value.upper()\n"
        "        environment.globals.update(create_entry=create_entry, explode=explode)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    return "scaf_child_test_extension.ChildExtension"


def test_renders_subdirectory_with_extensions_and_answers_without_running_tasks(
    copier_template, tmp_path, extension
):
    marker = tmp_path / "task-ran"
    child = copier_template(
        {
            "_subdirectory": "template",
            "_jinja_extensions": [extension],
            "_tasks": [
                [
                    sys.executable,
                    "-c",
                    (
                        "from pathlib import Path; Path('task-ran').touch(); "
                        f"Path({str(marker)!r}).touch()"
                    ),
                ]
            ],
            "label": {"type": "str", "default": "default"},
        },
        {
            "outside.txt": "ignore me",
            "template/normal.txt.jinja": "{{ label | upper_child }}",
            "template/{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers | to_json }}",
        },
    )
    answers = resolve_child_answers("child", child, {"label": "supplied"})
    result = render(child, answers)

    assert not marker.exists()
    assert result.name == "child"
    assert result.source == child
    assert result.answers == {"label": "supplied"}
    assert list(result.files) == ["normal.txt"]
    assert result.files["normal.txt"].text == "CHILD-SUPPLIED"


def test_dispositions_and_context_visibility(copier_template):
    child = copier_template(
        {},
        {
            "keep": "keep",
            "hide.txt": "excluded",
            "suppress.txt": "suppressed",
            "visible.txt": "visible",
            "docs/hide.txt": "not excluded",
            "binary.bin": "placeholder",
        },
    )
    # Commit invalid UTF-8 as a distinct offline source so Copier reads the pinned bytes.
    repo = Path(child.resolved_locator)
    (repo / "binary.bin").write_bytes(b"\xfe")
    git(repo, "commit", "-am", "Add binary")
    with ResolutionWorkspace(repo.parent / "binary-checkout") as workspace:
        child = workspace.resolve(str(repo), None, repo.parent)
        spec = child_spec(
            child,
            exclude=("hide.txt",),
            suppress=("hide.txt", "suppress.txt"),
            context=("**/*.txt", "binary.bin"),
        )
        result = render_child("child", child, spec, {}, "my-app")

    assert result.excluded == ("hide.txt",)
    assert result.suppressed == ("suppress.txt",)
    assert list(result.files) == [
        "binary.bin",
        "docs/hide.txt",
        "keep",
        "suppress.txt",
        "visible.txt",
    ]
    assert result.context_paths == (
        "binary.bin",
        "docs/hide.txt",
        "suppress.txt",
        "visible.txt",
    )
    assert {
        path: result.files[path].text
        for path in result.context_paths
        if result.files[path].kind == "text"
    } == {
        "docs/hide.txt": "not excluded",
        "suppress.txt": "suppressed",
        "visible.txt": "visible",
    }


@pytest.mark.parametrize(
    ("child_type", "parent_question", "expected"),
    [
        ("yaml", {"type": "str", "default": "3.10"}, "3.10"),
        ("json", {"type": "str", "default": "3.10"}, "3.10"),
        ("yaml", {"type": "yaml", "default": "!!binary MTIz"}, b"123"),
    ],
    ids=["yaml-string", "json-string", "yaml-bytes"],
)
def test_exact_mapped_value_keeps_its_type_in_output_and_state(
    tmp_path, isolate_git_config, child_type, parent_question, expected
):
    child = create_copier_template(
        tmp_path / "child",
        {key: {"type": child_type} for key in ("mapped", "literal")},
        {"values.jinja": "{{ mapped | pprint }}:{{ literal | pprint }}"},
    )
    manifest = {
        "dependencies": [
            {
                "name": "child",
                "repo": str(child),
                "answers": {"mapped": "{{ release }}", "literal": "3.10"},
            }
        ]
    }
    parent = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template", "release": parent_question},
        {"scaf.yaml": yaml.safe_dump(manifest)},
    )
    project = tmp_path / "project"
    assert main(["create", str(parent), str(project), "--defaults"]) == 0
    assert (project / "values").read_text() == f"{expected!r}:3.1"
    assert yaml.safe_load((project / ".scaf/answers/child.yml").read_text()) == {
        "mapped": expected,
        "literal": 3.1,
    }


def test_render_preserves_resolved_json_string(copier_template):
    child = copier_template(
        {"setting": {"type": "json"}},
        {"value.jinja": "{{ setting | to_json }}"},
    )
    answers = resolve_child_answers("child", child, {"setting": '"1"'})
    assert render(child, answers).files["value"].text == '"1"'


def test_render_preserves_resolved_yaml_bytes(copier_template):
    child = copier_template(
        {
            "setting": {
                "type": "yaml",
                "validator": "{% if setting is number %}expected bytes{% endif %}",
            }
        },
        {"value.jinja": "{{ setting }}"},
    )
    answers = resolve_child_answers("child", child, {"setting": "!!binary MTIz"})
    assert answers == {"setting": b"123"}
    assert render(child, answers).files["value"].text == "b'123'"


def test_render_preserves_child_validation_error(copier_template):
    child = copier_template(
        {
            "label": {
                "type": "str",
                "validator": "{% if label == 'bad' %}not allowed{% endif %}",
            }
        }
    )
    with pytest.raises(ScafAnswerError, match="child.*label.*not allowed"):
        render(child, {"label": "bad"})


def test_nested_child_rejected_before_loading_extensions(copier_template):
    child = copier_template(
        {"_jinja_extensions": ["missing_nested_test_extension.Extension"]},
        {"scaf.yaml": "dependencies: []"},
    )
    with pytest.raises(ScafValidationError, match=r"child.*scaf\.yaml"):
        render(child)


def test_extension_load_errors_are_wrapped(copier_template):
    child = copier_template(
        {"_jinja_extensions": ["missing_child_test_extension.Extension"]}
    )
    with pytest.raises(ScafTemplateError, match="child.*extensions"):
        render(child)


def test_extension_render_error_cleans_destination(
    copier_template, extension, tmp_path
):
    marker = tmp_path / "render-path"
    child = copier_template(
        {"_jinja_extensions": [extension], "marker": str(marker)},
        {"normal.jinja": "{{ explode(_copier_conf.dst_path, marker) }}"},
    )
    with pytest.raises(ScafTemplateError, match="child.*RuntimeError"):
        render(child, {"marker": str(marker)})
    assert not Path(marker.read_text()).exists()


@pytest.mark.parametrize(
    "kind", ["file-symlink", "directory-symlink", "fifo", "socket"]
)
def test_rejects_nonregular_rendered_output_without_reading_it(
    copier_template, extension, tmp_path, monkeypatch, kind
):
    target = tmp_path / "target"
    if kind == "directory-symlink":
        target.mkdir()
        (target / "payload").touch()
    else:
        target.write_bytes(b"not output")
    child = copier_template(
        {"_jinja_extensions": [extension], "kind": kind, "target": str(target)},
        {"normal.jinja": "{{ create_entry(kind, _copier_conf.dst_path, target) }}"},
    )
    read_bytes, iterdir = Path.read_bytes, Path.iterdir

    def forbid_read(path):
        if "unsafe" in path.parts or path == target:
            pytest.fail(f"attempted to read unsafe output: {path}")
        return read_bytes(path)

    def forbid_traversal(path):
        if "unsafe" in path.parts or path == target:
            pytest.fail(f"attempted to traverse unsafe output: {path}")
        return iterdir(path)

    monkeypatch.setattr(Path, "read_bytes", forbid_read)
    monkeypatch.setattr(Path, "iterdir", forbid_traversal)
    with pytest.raises(ScafValidationError, match="child.*unsafe"):
        render(child, {"kind": kind, "target": str(target)})


@pytest.mark.parametrize(
    "kind", ["escaping", "dangling", "subdirectory", "internal", "cycle"]
)
def test_source_link_policy(tmp_path, isolate_git_config, monkeypatch, kind):
    config = {"_subdirectory": "alias"} if kind == "subdirectory" else {}
    repo = create_copier_template(
        tmp_path / "source", config, {"real/normal": "inside"}
    )
    (tmp_path / "outside").write_text("outside")
    target = {
        "escaping": str(tmp_path / "outside"),
        "dangling": "missing",
        "subdirectory": "real",
        "internal": "real/normal",
        "cycle": ".",
    }[kind]
    (repo / "alias").symlink_to(target, target_is_directory=kind == "subdirectory")
    git(repo, "add", "alias")
    git(repo, "commit", "-m", "Add template symlink")
    read_bytes = Path.read_bytes

    def forbid_read(path):
        if kind != "internal" and (
            "alias" in path.parts or path == tmp_path / "outside"
        ):
            pytest.fail(f"attempted to read through unsafe source link: {path}")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", forbid_read)
    with ResolutionWorkspace(tmp_path / "checkout") as workspace:
        child = workspace.resolve(str(repo), None, tmp_path)
        if kind == "internal":
            assert render(child).files["alias"].text == "inside"
        else:
            with pytest.raises(ScafValidationError, match="child.*alias"):
                render(child)


def test_checkout_preflight_scans_each_directory_once(
    tmp_path, isolate_git_config, monkeypatch
):
    directories = [f"step-{i}" for i in range(4)]
    repo = create_copier_template(
        tmp_path / "source", {}, {f"{name}/payload": "data" for name in directories}
    )
    for current, following in zip(directories, directories[1:]):
        for link in ("first", "second"):
            (repo / current / link).symlink_to(
                f"../{following}", target_is_directory=True
            )
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add two aliases to every successive directory")

    scans = Counter()
    iterdir = Path.iterdir

    def count_scan(path):
        canonical = path.resolve()
        if canonical.name in directories:
            scans[canonical.name] += 1
        return iterdir(path)

    with ResolutionWorkspace(tmp_path / "checkout") as workspace:
        child = workspace.resolve(str(repo), None, tmp_path)
        monkeypatch.setattr(Path, "iterdir", count_scan)
        assert resolve_child_answers("child", child, {}) == {}

    assert scans == dict.fromkeys(directories, 1)


@pytest.mark.parametrize("phase", ["include", "render-load", "question-load"])
def test_validates_whole_checkout_before_loading_template(
    tmp_path, isolate_git_config, phase
):
    config = {"_subdirectory": "template"}
    if phase != "include":
        config["_jinja_extensions"] = ["unavailable_preflight_extension.Extension"]
    repo = create_copier_template(
        tmp_path / "source",
        config,
        {"template/output.jinja": "{% include 'outside-link' %}"},
    )
    outside = tmp_path / "outside"
    outside.write_text("not part of the checkout")
    (repo / "outside-link").symlink_to(outside)
    git(repo, "add", "outside-link")
    git(repo, "commit", "-m", "Add root-level include symlink")

    with ResolutionWorkspace(tmp_path / "checkout") as workspace:
        child = workspace.resolve(str(repo), None, tmp_path)
        with pytest.raises(ScafValidationError, match="child.*outside-link"):
            if phase == "question-load":
                resolve_child_answers("child", child, {})
            else:
                render(child)


def test_templated_output_path_cannot_escape_render_root(copier_template):
    child = copier_template(
        {"label": "default"}, {"{{ label }}.jinja": "not outside scratch"}
    )
    with pytest.raises(ScafValidationError, match="child.*relative path") as error:
        render(child, {"label": "../escape"})
    assert "{{ label }}.jinja" in str(error.value)
    assert "../escape" not in str(error.value)


def test_task_free_worker_preserves_extra_context_data(copier_template, tmp_path):
    source = copier_template(
        {"name": "default"},
        {"output.jinja": "{{ name }}: {{ scaf.children.child }}"},
    )
    root = tmp_path / "rendered"
    root.mkdir()
    with Worker(
        src_path=str(source.root),
        vcs_ref=source.commit,
        dst_path=root,
        data={"name": "supplied", "scaf": {"children": {"child": "present"}}},
        defaults=True,
        unsafe=True,
        quiet=True,
    ) as worker:
        Copier81Compatibility().render_without_tasks(worker)
    assert (root / "output").read_text() == "supplied: present"


@pytest.mark.parametrize("second", ["different", "same"])
def test_converging_paths_do_not_prompt(
    tmp_path, isolate_git_config, monkeypatch, second
):
    first_name = "{{ name }}.jinja"
    repo = create_copier_template(
        tmp_path / "source",
        {"name": "filename"},
        {first_name: "same", "{{ name | lower }}.jinja": second},
    )
    (repo / first_name).chmod(0o755)
    git(repo, "update-index", "--chmod=+x", first_name)
    git(repo, "commit", "-m", "Make first entry executable")

    # Copier uses filesystem iteration order; force the executable entry first.
    iterdir = Path.iterdir

    def first_entry_first(path):
        return iter(sorted(iterdir(path), key=lambda entry: entry.name != first_name))

    monkeypatch.setattr(Path, "iterdir", first_entry_first)

    def forbid_prompt(*args, **kwargs):
        pytest.fail("converging child output paths must not prompt")

    monkeypatch.setattr("copier.main.ask", forbid_prompt)
    with ResolutionWorkspace(tmp_path / "checkout") as workspace:
        child = workspace.resolve(str(repo), None, tmp_path)
        if second == "different":
            with pytest.raises(ScafValidationError, match="child.*same path") as error:
                render(child, {"name": "filename"})
            assert first_name in str(error.value)
            assert "{{ name | lower }}.jinja" in str(error.value)
            assert "filename" not in str(error.value)
        else:
            files = render(child, {"name": "filename"}).files
            assert list(files) == ["filename"]
            assert files["filename"].text == "same"
            assert normalized_file_mode(files["filename"].mode) == 0o755
