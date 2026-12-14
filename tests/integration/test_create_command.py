import hashlib
import os
import stat
import sys
import sysconfig
import tempfile
from pathlib import Path
from shutil import which

import pytest
import yaml
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, git, init_repository
from support.transaction_projects import load_project_state

from scaf_cli import copier_compat, copier_render
from scaf_cli.cli import main
from scaf_cli.managed_paths import normalized_file_mode

pytestmark = pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
)


@pytest.fixture
def parent(tmp_path, isolate_git_config):
    def make(*, config=None, files=None, dependencies=(), compose=None):
        return create_copier_template(
            tmp_path / "parent",
            {"_subdirectory": "template", **(config or {})},
            {
                "scaf.yaml": yaml.safe_dump(
                    {"dependencies": list(dependencies), "compose": compose or {}}
                ),
                "template/name.jinja": "{{ _folder_name }}",
                **(files or {}),
            },
        )

    return make


def assert_cli_error(capsys, args, error_class, text):
    assert main(args) == 2
    stderr = capsys.readouterr().err
    assert f"{error_class}: " in stderr
    assert text in stderr
    assert "Traceback" not in stderr


@pytest.fixture
def resolution_scratch(tmp_path, monkeypatch):
    root = tmp_path / "temporary"
    root.mkdir()
    monkeypatch.setenv("TMPDIR", str(root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    yield
    assert not list(root.iterdir())


def test_create_composes_into_missing_nested_destination(parent, tmp_path, monkeypatch):
    parent()
    monkeypatch.chdir(tmp_path)

    assert main(["create", "./parent", "./missing/nested/proj"]) == 0
    destination = tmp_path / "missing/nested/proj"
    assert (destination / "name").read_text() == "proj"
    assert (destination / ".scaf/state.json").is_file()
    assert list(destination.parent.iterdir()) == [destination]


@pytest.mark.parametrize("command", ["validate", "offline", "create"])
def test_recursive_manifest_alias_is_rejected_without_publication(
    parent, tmp_path, capsys, command
):
    create_copier_template(
        tmp_path / "child", {"value": {"type": "yaml", "when": False}}
    )
    source = parent(
        files={
            "scaf.yaml": "dependencies:\n"
            "  - name: child\n"
            "    repo: ../child\n"
            "    answers:\n"
            "      value: &loop [*loop]\n"
        }
    )
    destination = tmp_path / "project"
    args = {
        "validate": ["validate", str(source)],
        "offline": ["validate", str(source), "--offline"],
        "create": ["create", str(source), str(destination), "--defaults"],
    }[command]
    assert_cli_error(capsys, args, "ScafValidationError", "Recursive YAML alias")
    assert not destination.exists()
    assert not list(tmp_path.glob(".project.scaf-*"))


def test_create_loads_confined_parent_config_only_once(
    parent, tmp_path, copier_config_loads
):
    source = parent(
        files={
            "copier.yaml": "_subdirectory: template\n---\n!include questions.yaml\n",
            "questions.yaml": "greeting: hello\n",
            "template/greeting.txt.jinja": "{{ greeting }}",
        }
    )
    destination = tmp_path / "project"
    assert main(["create", str(source), str(destination), "--defaults"]) == 0
    assert (destination / "greeting.txt").read_text() == "hello"
    assert len(copier_config_loads) == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to mode 0500 directories")
def test_create_reports_unwritable_staging_parent(parent, tmp_path, capsys):
    source = parent()
    target = tmp_path / "unwritable"
    target.mkdir(mode=0o500)
    destination = target / "project"
    try:
        assert_cli_error(
            capsys,
            ["create", str(source), str(destination), "--defaults"],
            "ScafTransactionError",
            str(target / ".project.scaf-"),
        )
        assert list(target.iterdir()) == []
    finally:
        target.chmod(0o700)


@pytest.mark.parametrize(
    "command", ["create", "preview", "validate", "offline", "git+path", "update"]
)
def test_compose_parent_must_be_git_root(
    tmp_path, isolate_git_config, monkeypatch, capsys, command
):
    mono = init_repository(tmp_path / "mono")
    source = create_copier_template(
        mono / "tmpl",
        {"_subdirectory": "template"},
        {"scaf.yaml": "{}\n", "template/file": "parent"},
    )
    destination = tmp_path / "project"
    create = ["create", str(source), str(destination), "--defaults"]
    if command == "update":
        assert main(create) == 0
        monkeypatch.chdir(destination)
        capsys.readouterr()

    (source / ".git").rename(tmp_path / "original-git")
    commit_files(mono, {}, "Track the template in a monorepo")
    assert git(mono, "status", "--porcelain") == ""
    assert_cli_error(
        capsys,
        {
            "create": create,
            "preview": ["preview", str(source), "--defaults"],
            "validate": ["validate", str(source)],
            "offline": ["validate", str(source), "--offline"],
            "git+path": ["validate", f"git+{source}"],
            "update": ["update"],
        }[command],
        "ScafResolveError",
        f"Compose parent must be the root of its Git repository (inside {mono})",
    )


def test_online_validate_ignores_venv_symlink_and_create_uses_commit(parent, tmp_path):
    source = parent(files={".gitignore": ".venv/\n"})
    interpreter = source / ".venv/bin/python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    assert git(source, "status", "--porcelain") == ""

    assert main(["validate", str(source)]) == 0
    destination = tmp_path / "project"
    assert main(["create", str(source), str(destination), "--defaults"]) == 0
    assert (destination / "name").read_text() == "project"
    assert not (destination / ".venv").exists()


def test_online_validate_rejects_directory_symlink_cycle_by_path_and_url(
    parent, capsys
):
    source = parent(files={"template/a/marker": "a", "template/b/marker": "b"})
    (source / "template/a/to-b").symlink_to("../b", target_is_directory=True)
    (source / "template/b/to-a").symlink_to("../a", target_is_directory=True)
    commit_files(source, {}, "Add confined directory symlink cycle")
    assert git(source, "status", "--porcelain") == ""

    for locator in (source.as_uri(), str(source)):
        assert_cli_error(
            capsys,
            ["validate", locator],
            "ScafValidationError",
            "Unsafe source directory cycle",
        )


def test_online_validate_skips_ignored_entries_under_symlink_target(parent, tmp_path):
    source = parent(
        files={".gitignore": "ignored/\n", "template/z-target/marker": "data"}
    )
    (source / "template/a-alias").symlink_to("z-target", target_is_directory=True)
    commit_files(source, {}, "Add a confined directory symlink")
    ignored = source / "template/z-target/ignored"
    ignored.mkdir()
    (ignored / "outside").symlink_to(tmp_path, target_is_directory=True)
    assert git(source, "status", "--porcelain") == ""

    assert main(["validate", str(source)]) == 0


def test_online_validate_rejects_committed_escaping_source_symlink(
    parent, tmp_path, capsys
):
    source = parent()
    outside = tmp_path / "outside"
    outside.write_text("outside\n")
    link = source / "template/outside"
    link.symlink_to(outside)
    git(source, "add", "template/outside")
    git(source, "commit", "-m", "Add escaping symlink")

    destination = tmp_path / "project"
    assert main(["create", str(source), str(destination), "--defaults"]) == 2
    create_error = capsys.readouterr().err
    assert create_error == (
        "ScafValidationError: Parent: Unsafe source symlink 'template/outside'.\n"
    )
    assert main(["validate", str(source)]) == 2
    assert capsys.readouterr().err == create_error


@pytest.mark.parametrize(
    "require_render", [False, True], ids=["child-only", "render-rule"]
)
def test_create_child_only_parent_without_template_directory(
    tmp_path, isolate_git_config, capsys, require_render
):
    child = create_copier_template(
        tmp_path / "child", {}, {"child.txt": "child output"}
    )
    manifest = {"dependencies": [{"name": "child", "repo": str(child)}]}
    if require_render:
        manifest["compose"] = {"parent.txt": {"strategy": "render"}}
    source = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template"},
        {"scaf.yaml": yaml.safe_dump(manifest)},
    )
    assert not (source / "template").exists()
    destination = tmp_path / "project"
    args = ["create", str(source), str(destination), "--defaults"]
    if require_render:
        assert_cli_error(
            capsys, args, "ScafValidationError", "missing its required parent output"
        )
        assert not destination.exists()
    else:
        assert main(args) == 0
        assert {path.name for path in destination.iterdir()} == {"child.txt", ".scaf"}
        assert (destination / "child.txt").read_text() == "child output"


@pytest.mark.parametrize("template_role", ["parent", "child"])
@pytest.mark.parametrize(
    "spellings", [("FOO", "foo"), ("caf\u00e9.txt", "cafe\u0301.txt")]
)
def test_create_rejects_rendered_case_aliases_with_identical_bytes(
    parent, tmp_path, monkeypatch, capsys, template_role, spellings
):
    config = dict(zip(("first", "second"), spellings))
    files = {"{{ first }}.jinja": "same", "{{ second }}.jinja": "same"}
    if template_role == "parent":
        source = parent(
            config=config,
            files={f"template/{path}": body for path, body in files.items()},
        )
    else:
        child = create_copier_template(tmp_path / "child", config, files)
        source = parent(dependencies=[{"name": "child", "repo": str(child)}])

    inspect = copier_compat.inspect_managed_path

    def case_insensitive_inspect(root, path):
        if path in spellings:
            for spelling in spellings:
                facts = inspect(root, spelling)
                if facts.kind == "regular":
                    return facts
        return inspect(root, path)

    monkeypatch.setattr(copier_compat, "inspect_managed_path", case_insensitive_inspect)
    destination = tmp_path / "project"
    assert_cli_error(
        capsys,
        ["create", str(source), str(destination), "--defaults"],
        "ScafConflictError",
        "Rendered paths collide ignoring case",
    )
    assert not destination.exists()


@pytest.mark.parametrize("command", ["preview", "create"])
@pytest.mark.parametrize(
    "suppressed", [False, True], ids=["pass-through", "suppressed"]
)
def test_unicode_alias_between_parent_and_child_is_a_collision(
    parent, tmp_path, capsys, command, suppressed
):
    composed, decomposed = "caf\u00e9.txt", "cafe\u0301.txt"
    child = create_copier_template(
        tmp_path / "child", {"filename": decomposed}, {"{{ filename }}.jinja": "same"}
    )
    source = parent(
        config={"filename": composed},
        files={"template/{{ filename }}.jinja": "same"},
        dependencies=[
            {
                "name": "child",
                "repo": str(child),
                "suppress": [decomposed] if suppressed else [],
            }
        ],
    )
    destination = tmp_path / "project"
    if command == "preview":
        assert main(["preview", str(source), "--defaults"]) == 0
        report = capsys.readouterr().out
        assert "Unresolved conflicts:" in report
        assert "collide ignoring case" in report
        assert composed in report and decomposed in report
    else:
        assert_cli_error(
            capsys,
            ["create", str(source), str(destination), "--defaults"],
            "ScafConflictError",
            "collide ignoring case",
        )
    assert not destination.exists()


@pytest.mark.parametrize("template_role", ["parent", "child"])
def test_create_rejects_answer_artifact_alias(
    parent, tmp_path, monkeypatch, capsys, template_role
):
    artifact, alias = ".copier-answers.yml", ".COPIER-ANSWERS.YML"
    if template_role == "parent":
        source = parent(files={f"template/{alias}": "template output"})
    else:
        child = create_copier_template(
            tmp_path / "child", {}, {alias: "template output"}
        )
        source = parent(dependencies=[{"name": "child", "repo": str(child)}])

    inspect = copier_render.inspect_managed_path

    def case_insensitive_inspect(root, path):
        entry = inspect(root, path)
        if path == artifact and entry.kind == "missing":
            return inspect(root, alias)
        return entry

    monkeypatch.setattr(copier_render, "inspect_managed_path", case_insensitive_inspect)
    destination = tmp_path / "project"
    assert main(["create", str(source), str(destination), "--defaults"]) == 2
    error = capsys.readouterr().err
    assert "reserved answer artifact" in error and alias in error and artifact in error
    assert not destination.exists()


def test_create_maps_child_answers_with_builtin_parent_filters(parent, tmp_path):
    create_copier_template(
        tmp_path / "child",
        {"selected": {"type": "str"}},
        {"selected.txt.jinja": "{{ selected }}"},
    )
    source = parent(
        config={"lines": "drop this\nkeep this"},
        dependencies=[
            {
                "name": "tool",
                "repo": "../child",
                "answers": {"selected": "{{ lines | lines_matching('^keep') }}"},
            }
        ],
    )
    destination = tmp_path / "project"
    assert main(["create", str(source), str(destination), "--defaults"]) == 0
    assert (destination / "selected.txt").read_text() == "keep this"


@pytest.mark.usefixtures("resolution_scratch")
def test_create_composes_three_children_and_persists_state(
    parent, tmp_path, monkeypatch
):
    one = create_copier_template(
        tmp_path / "first",
        {
            "label": {"type": "str"},
            "mapped_secret": {"type": "str"},
            "child_secret": {"default": "child-only", "secret": True},
            "_jinja_extensions": ["jinja2.ext.do"],
            "_tasks": [[sys.executable, "-c", "raise SystemExit('child task ran')"]],
        },
        {
            "README.md.jinja": "{% set v = [] %}{% do v.append(label) %}{{ v[0] }}",
            "joined": "one",
            "choice": "wrong",
            "exclude-me": "discard",
            "suppress-me": "not selected",
            "run": "#!/bin/sh\n",
        },
    )
    (one / "run").chmod(0o755)
    git(one, "add", "run")
    git(one, "commit", "-m", "Make executable")
    two = create_copier_template(
        tmp_path / "second", {}, {"joined": "two", "choice": "prefer me"}
    )
    three = create_copier_template(tmp_path / "third", {}, {"joined": "three"})
    (three / "binary").write_bytes(b"\x00\xff")
    git(three, "add", "binary")
    git(three, "commit", "-m", "Add binary")
    git(two, "tag", "v2.0.0")
    source = parent(
        config={
            "label": "unused-default",
            "token": {"default": "parent-only", "secret": True},
            "_jinja_extensions": ["jinja2.ext.do"],
        },
        files={
            "template/README.md.jinja": (
                "{% set v = [] %}{% do v.append(scaf.children.first.text['README.md']) %}"
                "{{ _folder_name }}: {{ v[0] }}"
            )
        },
        dependencies=(
            {
                "name": "first",
                "repo": "../first",
                "answers": {"label": "{{ label }}", "mapped_secret": "{{ token }}"},
                "exclude": ["exclude-me"],
                "suppress": ["README.md", "suppress-me"],
                "context": ["README.md"],
            },
            {"name": "second", "repo": "../second", "ref": "v2.0.0"},
            {"name": "third", "repo": "../third"},
        ),
        compose={
            "README.md": {"strategy": "render"},
            "choice": {"strategy": "prefer", "source": "second"},
            "joined": {
                "strategy": "concat",
                "sources": ["third", "first", "second"],
                "separator": "|",
            },
        },
    )
    (tmp_path / "answers.yml").write_text("label: customized\n")
    monkeypatch.chdir(tmp_path)
    assert (
        main(
            [
                "create",
                "parent",
                "project",
                "--defaults",
                "--answers-file",
                "answers.yml",
            ]
        )
        == 0
    )
    destination = tmp_path / "project"
    outputs = {
        "README.md": (b"project: customized", "render", (), False, "text"),
        "binary": (b"\x00\xff", "child", ("third",), False, "binary"),
        "choice": (b"prefer me", "prefer", ("second",), False, "text"),
        "joined": (
            b"three|one|two",
            "concat",
            ("third", "first", "second"),
            False,
            "text",
        ),
        "name": (b"project", "parent", (), False, "text"),
        "run": (b"#!/bin/sh\n", "child", ("first",), True, "text"),
    }
    assert {item.name for item in destination.iterdir()} == {".scaf", *outputs}
    state = load_project_state(destination)
    assert state.answers == {
        "parent": {"label": "customized"},
        "first": {"label": "customized"},
        "second": {},
        "third": {},
    }
    assert state.manifest["parent"] == {"repo": str(source), "requested_ref": None}
    assert state.manifest["dependencies"][0]["repo"] == "../first"
    assert state.lock["parent"]["commit"] == git(source, "rev-parse", "HEAD")
    assert state.lock["children"]["second"] == {
        "repo": str(two),
        "requested_ref": "v2.0.0",
        "selector_kind": "tag",
        "selected_ref": "v2.0.0",
        "commit": git(two, "rev-parse", "HEAD"),
    }
    assert {name: lock["commit"] for name, lock in state.lock["children"].items()} == {
        name: git(repo, "rev-parse", "HEAD")
        for name, repo in zip(("first", "second", "third"), (one, two, three))
    }
    assert [record.path for record in state.files] == sorted(outputs)
    for record in state.files:
        content, owner, sources, executable, kind = outputs[record.path]
        path = destination / record.path
        assert path.read_bytes() == content
        assert (record.owner, record.sources, record.executable, record.kind) == (
            owner,
            sources,
            executable,
            kind,
        )
        assert record.mode == normalized_file_mode(path.stat().st_mode)
        assert bool(record.mode & 0o111) is executable
        assert record.sha256 == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize(("umask", "mode"), [(0o002, 0o775), (0o022, 0o755)])
def test_create_root_uses_umask(parent, tmp_path, umask, mode):
    source = parent()
    project = tmp_path / "project"
    previous = os.umask(umask)
    try:
        assert main(["create", str(source), str(project), "--defaults"]) == 0
    finally:
        os.umask(previous)
    assert stat.S_IMODE(project.stat().st_mode) == mode


def test_create_maps_hidden_parent_answers(parent, tmp_path):
    create_copier_template(
        tmp_path / "child",
        {name: {"type": "str"} for name in ("broker", "default_broker", "credential")},
        {"broker.txt.jinja": "{{ broker }} / {{ default_broker }} / {{ credential }}"},
    )
    source = parent(
        config={
            "use_celery": {"type": "bool", "default": False},
            "celery_broker": {"default": "redis", "when": "{{ use_celery }}"},
            "celery_password": {
                "default": "hidden-password",
                "when": False,
                "secret": True,
            },
            "no_default": {"type": "str", "when": False},
        },
        files={"template/README.md.jinja": "{{ celery_broker }}"},
        dependencies=(
            {
                "name": "child",
                "repo": "../child",
                "answers": {
                    "broker": "{{ celery_broker if use_celery else 'none' }}",
                    "default_broker": "{{ no_default if use_celery else celery_broker }}",
                    "credential": "{{ celery_password }}",
                },
            },
        ),
    )
    project = tmp_path / "project"
    assert main(["create", str(source), str(project), "--defaults"]) == 0
    assert (project / "README.md").read_text() == "redis"
    assert (project / "broker.txt").read_text() == "none / redis / hidden-password"
    assert load_project_state(project).answers == {
        "parent": {"use_celery": False},
        "child": {"broker": "none", "default_broker": "redis"},
    }


@pytest.mark.parametrize(
    "problem",
    [
        "invalid-manifest",
        "non-git",
        "dirty",
        "missing-config",
        "missing-subdirectory",
        "other-subdirectory",
    ],
)
def test_compose_dispatch_errors_never_run_templates(problem, parent, tmp_path, capsys):
    task = [
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(tmp_path / 'task-ran')!r}).touch()",
    ]
    if problem == "non-git":
        source = tmp_path / "non-git"
        source.mkdir()
        (source / "scaf.yaml").write_text("dependencies: []\n")
    elif problem == "dirty":
        source = create_copier_template(tmp_path / "dirty", {"_tasks": [task]})
        (source / "scaf.yaml").write_text("dependencies: []\n")
    elif problem == "missing-config":
        source = parent()
        git(source, "rm", "copier.yaml")
        git(source, "commit", "-m", "Remove configuration")
    elif problem == "missing-subdirectory":
        source = create_copier_template(
            tmp_path / "no-subdir",
            {"_tasks": [task]},
            {"scaf.yaml": "dependencies: []\n"},
        )
    else:
        source = parent(
            config={
                "_tasks": [task],
                **(
                    {"_subdirectory": "other"}
                    if problem == "other-subdirectory"
                    else {}
                ),
            },
            files=(
                {"scaf.yaml": "dependencies: {"}
                if problem == "invalid-manifest"
                else None
            ),
        )
    expectations = {
        "invalid-manifest": ("ScafValidationError", "scaf.yaml"),
        "non-git": ("ScafResolveError", "Git"),
        "dirty": ("ScafResolveError", "dirty"),
        "missing-config": ("ScafValidationError", "copier.yaml"),
        "missing-subdirectory": ("ScafValidationError", "_subdirectory: template"),
        "other-subdirectory": ("ScafValidationError", "_subdirectory: template"),
    }
    destination = tmp_path / "output"
    assert_cli_error(
        capsys,
        ["create", str(source), str(destination), "--defaults"],
        *expectations[problem],
    )
    assert not (tmp_path / "task-ran").exists()
    assert not destination.exists()


def test_ref_adding_or_removing_manifest_selects_pipeline(parent, tmp_path):
    source = parent()
    git(source, "branch", "compose")
    git(source, "rm", "scaf.yaml")
    git(source, "commit", "-m", "Remove manifest")
    for ref in ("main", "compose"):
        destination = tmp_path / ref
        assert (
            main(
                [
                    "create",
                    str(source),
                    str(destination),
                    "--defaults",
                    "--vcs-ref",
                    ref,
                ]
            )
            == 0
        )
        assert (destination / "name").read_text() == ref
        assert (destination / ".scaf").is_dir() is (ref == "compose")


@pytest.mark.parametrize(
    ("files", "reason", "paths"),
    [
        ({"template/Docs/a.txt": "a"}, "case", ("Docs/a.txt", "docs/b.txt")),
        ({"template/{{ '.git' }}/example.txt": "a"}, "reserved", (".git/example.txt",)),
        ({"template/{{ '.GiT' }}/example.txt": "a"}, "reserved", (".GiT/example.txt",)),
    ],
)
def test_preview_reports_unsafe_ownership_and_create_refuses_it(
    parent, tmp_path, capsys, files, reason, paths
):
    dependencies = ()
    if reason == "case":
        child = create_copier_template(tmp_path / "child", {}, {"docs/b.txt": "b"})
        dependencies = ({"name": "child", "repo": str(child)},)
    source = parent(files=files, dependencies=dependencies)
    destination = tmp_path / "project"

    assert main(["preview", str(source), "--defaults"]) == 0
    report = capsys.readouterr().out
    assert "Unresolved conflicts:" in report
    assert reason in report and all(path in report for path in paths)
    assert_cli_error(
        capsys,
        ["create", str(source), str(destination), "--defaults"],
        "ScafConflictError",
        reason,
    )
    assert not destination.exists()


def test_parent_task_git_init_creates_an_unmanaged_repository(
    parent, tmp_path, monkeypatch
):
    source = parent(config={"_tasks": [["git", "init"]]})
    destination = tmp_path / "project"
    assert main(["create", str(source), str(destination), "--defaults"]) == 0
    assert (destination / ".git/HEAD").is_file()
    assert [record.path for record in load_project_state(destination).files] == ["name"]
    monkeypatch.chdir(destination)
    assert main(["status"]) == 0
    assert main(["update"]) == 0
    assert (destination / ".git/HEAD").is_file()


def test_parent_task_runs_once_after_state_in_staging_and_keeps_pre_task_hash(
    parent, tmp_path, monkeypatch
):
    scripts = Path(sysconfig.get_path("scripts"))
    git_only = tmp_path / "bin"
    git_only.mkdir()
    (git_only / "git").symlink_to(which("git"))
    monkeypatch.setenv("PATH", str(git_only))
    assert all((scripts / tool).is_file() for tool in ("black", "isort"))
    command = """
from pathlib import Path
assert Path.cwd().name.startswith('.output.scaf-')
assert Path('.scaf/state.json').is_file()
assert Path('name').read_text() == '{{ _folder_name }}' == 'output'
with Path('created').open('x') as f:
    f.write('unmanaged')
Path('name').write_text('changed')
"""
    source = parent(
        config={
            "_tasks": [
                [sys.executable, "-c", command],
                ["black", "--version"],
                ["isort", "--version"],
            ]
        }
    )
    destination = tmp_path / "output"
    assert main(["create", str(source), str(destination), "--defaults"]) == 0
    assert (destination / "created").read_text() == "unmanaged"
    assert (destination / "name").read_text() == "changed"
    (record,) = load_project_state(destination).files
    assert record.path == "name"
    assert record.sha256 == hashlib.sha256(b"output").hexdigest()
    assert (
        record.sha256 != hashlib.sha256((destination / "name").read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("mutation", ["content", "remove", "add", "mode", "symlink"])
def test_metadata_changes_abort_create(parent, tmp_path, capsys, mutation):
    operation = {
        "content": "p.write_text('changed')",
        "remove": "p.unlink()",
        "add": "p.with_name('extra').mkdir()",
        "mode": "p.chmod(p.stat().st_mode ^ 0o100)",
        "symlink": "p.rename('copy'); p.symlink_to('../copy')",
    }[mutation]
    source = parent(
        config={
            "_tasks": [
                [
                    sys.executable,
                    "-c",
                    f"from pathlib import Path; p=Path('.scaf/state.json'); {operation}",
                ]
            ]
        }
    )
    destination = tmp_path / "output"
    assert_cli_error(
        capsys,
        ["create", str(source), str(destination), "--defaults"],
        "ScafTemplateError",
        ".scaf/",
    )
    assert not destination.exists()
    assert not list(tmp_path.glob(".output.scaf-*"))


@pytest.mark.usefixtures("resolution_scratch")
@pytest.mark.parametrize("failure", [None, "compose", "task"])
def test_workspace_cleanup_and_task_failure_boundary(parent, tmp_path, capsys, failure):
    outside = tmp_path / "outside"
    command = f"from pathlib import Path; Path({str(outside)!r}).touch()"
    if failure == "task":
        command += "; raise SystemExit(17)"
    source = parent(
        config={"_tasks": [[sys.executable, "-c", command]]},
        compose={"missing": {"strategy": "render"}} if failure == "compose" else None,
    )
    destination = tmp_path / "output"
    args = ["create", str(source), str(destination), "--defaults", "--vcs-ref", "HEAD"]
    if failure == "compose":
        assert_cli_error(capsys, args, "ScafValidationError", "missing")
    elif failure == "task":
        assert_cli_error(capsys, args, "ScafTemplateError", "exit status 17")
    else:
        assert main(args) == 0
    assert destination.exists() is (failure is None)
    assert outside.exists() is (failure != "compose")
    assert not list(tmp_path.glob(".output.scaf-*"))


def test_existing_destination_stops_before_source_and_answers(tmp_path, capsys):
    destination = tmp_path / "existing"
    destination.symlink_to("absent")
    assert_cli_error(
        capsys,
        [
            "create",
            str(tmp_path / "no-source"),
            str(destination),
            "--answers-file",
            str(tmp_path / "no-answers"),
        ],
        "ScafValidationError",
        "already exists",
    )
    assert destination.is_symlink()


def test_candidate_analysis_and_assembly_do_not_touch_destination(parent, tmp_path):
    from scaf_cli.candidate import (
        AnswerInputs,
        CandidateRequest,
        ParentLocator,
        build_compose_candidate,
        resolve_compose_parent,
        resolve_composition,
    )
    from scaf_cli.sources import ResolutionWorkspace

    child = create_copier_template(
        tmp_path / "child",
        {},
        {"normal": "output", "hidden": "context", "drop": "unused"},
    )
    repo = parent(
        dependencies=[
            {
                "name": "child",
                "repo": str(child),
                "exclude": ["drop"],
                "suppress": ["hidden"],
                "context": ["hidden"],
            }
        ]
    )
    destination = tmp_path / "output"
    with ResolutionWorkspace(tmp_path / "sources") as workspace:
        resolved = resolve_compose_parent(
            workspace, ParentLocator.parse(str(repo)), None, tmp_path
        )
        analysis = resolve_composition(
            CandidateRequest(
                workspace,
                resolved,
                AnswerInputs({}, True, False, False),
                destination.name,
            )
        )
        assert not destination.exists()
        assert analysis.classifications == {
            "child": {
                "excluded": ("drop",),
                "suppressed": ("hidden",),
                "context": ("hidden",),
                "pass_through": ("normal",),
            }
        }
        candidate = build_compose_candidate(analysis)
        assert not destination.exists()
        assert candidate.files["name"].content == b"output"


def test_compose_parent_resolver_rejects_non_git_single_template(tmp_path):
    from scaf_cli.candidate import ParentLocator, resolve_compose_parent
    from scaf_cli.errors import ScafValidationError
    from scaf_cli.sources import ResolutionWorkspace

    source = tmp_path / "single"
    source.mkdir()
    with ResolutionWorkspace(tmp_path / "sources") as workspace:
        with pytest.raises(ScafValidationError, match="Compose parent.*scaf.yaml"):
            resolve_compose_parent(
                workspace, ParentLocator.parse(str(source)), None, tmp_path
            )


@pytest.mark.parametrize(
    "manifest_status",
    ["untracked", "ignored", "modified", "assume-unchanged", "skip-worktree"],
)
def test_dirty_manifest_cannot_fall_back_even_at_manifest_free_tag(
    tmp_path, isolate_git_config, capsys, manifest_status
):
    repo = create_copier_template(tmp_path / "parent", {}, {"value": "base"})
    git(repo, "tag", "v1.0.0")
    manifest = repo / "scaf.yaml"
    if manifest_status == "ignored":
        (repo / ".git" / "info" / "exclude").write_text("scaf.yaml\n")
    if manifest_status not in {"untracked", "ignored"}:
        manifest.write_text("dependencies: []\n")
        git(repo, "add", "scaf.yaml")
        git(repo, "commit", "-m", "Add manifest")
    if manifest_status in {"assume-unchanged", "skip-worktree"}:
        git(repo, "update-index", f"--{manifest_status}", "scaf.yaml")
    manifest.write_text("dependencies: invalid\n")
    destination = tmp_path / "output"
    assert_cli_error(
        capsys,
        ["create", str(repo), str(destination), "--defaults", "--vcs-ref", "v1.0.0"],
        "ScafResolveError",
        "cannot determine" if manifest_status == "skip-worktree" else "dirty",
    )
    assert not destination.exists()


def test_head_dispatch_does_not_fall_back_after_observing_compose(
    parent, tmp_path, monkeypatch, capsys
):
    from scaf_cli.copier_compat import Copier81Compatibility

    source = parent()
    snapshot = Copier81Compatibility.template_snapshot

    def remove_manifest(worker):
        root = snapshot(worker)
        if worker.vcs_ref == "HEAD":
            git(source, "rm", "scaf.yaml")
            git(source, "commit", "-m", "Remove manifest")
        return root

    monkeypatch.setattr(
        Copier81Compatibility, "template_snapshot", staticmethod(remove_manifest)
    )
    destination = tmp_path / "output"
    assert_cli_error(
        capsys,
        ["create", str(source), str(destination), "--defaults", "--vcs-ref", "HEAD"],
        "ScafResolveError",
        "changed",
    )
    assert not destination.exists()


@pytest.mark.parametrize("deletion", ["staged", "unstaged"])
@pytest.mark.parametrize("ref", ["HEAD", "v1.0.0"])
def test_deleted_manifest_is_dirty_even_at_manifest_free_tag(
    tmp_path, isolate_git_config, capsys, deletion, ref
):
    repo = create_copier_template(
        tmp_path / "parent", {"_subdirectory": "template"}, {"template/value": "file"}
    )
    git(repo, "tag", "v1.0.0")
    (repo / "scaf.yaml").write_text("dependencies: []\n")
    git(repo, "add", "scaf.yaml")
    git(repo, "commit", "-m", "Add Compose manifest")
    if deletion == "staged":
        git(repo, "rm", "scaf.yaml")
    else:
        (repo / "scaf.yaml").unlink()
    destination = tmp_path / "output"
    assert_cli_error(
        capsys,
        ["create", str(repo), str(destination), "--defaults", "--vcs-ref", ref],
        "ScafResolveError",
        "dirty",
    )
    assert not destination.exists()


@pytest.mark.parametrize("ref", ["HEAD", "v1.0.0"])
def test_sparse_compose_parent_still_requires_full_clone(parent, tmp_path, capsys, ref):
    repo = parent(files={"outside/absent": "file"})
    git(repo, "tag", "v1.0.0")
    git(repo, "sparse-checkout", "set", "--cone", "template")
    destination = tmp_path / "output"
    assert_cli_error(
        capsys,
        ["create", str(repo), str(destination), "--defaults", "--vcs-ref", ref],
        "ScafResolveError",
        "sparse",
    )
    assert not destination.exists()


def test_malformed_compose_parent_tasks_use_same_validation(parent, tmp_path, capsys):
    repo = parent(config={"_tasks": [[]]})
    destination = tmp_path / "output"
    assert_cli_error(
        capsys,
        ["create", str(repo), str(destination), "--defaults"],
        "ScafTemplateError",
        "_tasks[0]",
    )
    assert not destination.exists()


@pytest.mark.usefixtures("resolution_scratch")
def test_direct_composition_clone_failure_leaves_no_temporary_checkout(
    parent, tmp_path
):
    from scaf_cli.candidate import (
        AnswerInputs,
        CandidateRequest,
        ParentLocator,
        resolve_compose_parent,
        resolve_composition,
    )
    from scaf_cli.errors import ScafResolveError
    from scaf_cli.sources import ResolutionWorkspace

    repo = parent()
    commit = git(repo, "rev-parse", "HEAD")
    (repo / ".gitmodules").write_text(
        '[submodule "broken"]\n\tpath = broken\n\turl = ./nonexistent\n'
    )
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},broken")
    git(repo, "add", ".gitmodules")
    git(repo, "commit", "-m", "Add broken submodule")
    (repo / "broken").mkdir()
    assert not git(repo, "status", "--porcelain")
    workspace_root = tmp_path / "workspace"
    with ResolutionWorkspace(workspace_root) as workspace:
        resolved = resolve_compose_parent(
            workspace, ParentLocator.parse(str(repo)), None, tmp_path
        )
        with pytest.raises(ScafResolveError, match="Cannot snapshot template"):
            resolve_composition(
                CandidateRequest(
                    workspace, resolved, AnswerInputs({}, True, False, False), "project"
                )
            )
    assert not list(workspace_root.iterdir())


def test_create_child_cannot_declare_questions_via_outside_include(
    parent, tmp_path, capsys
):
    outside = tmp_path / "external.yaml"
    outside.write_text("label: external\n")
    create_copier_template(
        tmp_path / "child",
        {},
        {"copier.yaml": f"!include {outside}\n", "value.jinja": "{{ label }}"},
    )
    source = parent(dependencies=[{"name": "child", "repo": "../child"}])
    destination = tmp_path / "output"

    assert_cli_error(
        capsys,
        ["create", str(source), str(destination), "--defaults"],
        "ScafValidationError",
        str(outside),
    )
    assert not destination.exists()
