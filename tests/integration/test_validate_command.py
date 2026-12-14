import re
import sys
import tempfile

import jinja2.environment
import pytest
import yaml
from copier import Worker, vcs
from copier.template import load_template_config
from jinja2 import Template
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, create_tag, git

from scaf_cli import copier_compat
from scaf_cli.cli import main
from scaf_cli.git_client import GitClient


def make_parent(root, manifest, config=None, *, git=False):
    settings = {"_subdirectory": "template", **(config or {})}
    files = {
        "scaf.yaml": yaml.safe_dump(manifest),
        "template/file.jinja": "{{ missing }}",
    }
    if git:
        return create_copier_template(root, settings, files)
    root.mkdir()
    (root / "copier.yaml").write_text(yaml.safe_dump(settings))
    (root / "scaf.yaml").write_text(files["scaf.yaml"])
    return root


def forbidden(*args, **kwargs):
    pytest.fail("Static validation attempted a forbidden operation")


@pytest.mark.parametrize(
    ("location", "command"),
    [
        ("manifest", "validate"),
        ("manifest", "create"),
        ("parent", "validate"),
        ("parent", "create"),
        ("child", "validate"),
    ],
)
@pytest.mark.parametrize(
    ("tag", "error_type"), [("bool", "KeyError"), ("timestamp", "AttributeError")]
)
def test_yaml_constructor_errors_do_not_reveal_scalars(
    tmp_path, isolate_git_config, capsys, command, location, tag, error_type
):
    value = "x" if tag == "timestamp" else "private-config-value"
    scalar = f"!!{tag} {value}"
    files = {"scaf.yaml": "{}\n", "template/file": "contents"}
    if location == "manifest":
        files["scaf.yaml"] = f"compose: {scalar}\n"
    elif location == "parent":
        files["copier.yaml"] = f"_subdirectory: template\nquestion: {scalar}\n"
    else:
        create_copier_template(
            tmp_path / "child", {}, {"copier.yaml": f"question: {scalar}\n"}
        )
        files["scaf.yaml"] = "dependencies:\n  - name: child\n    repo: ../child\n"
    source = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template"},
        files,
    )
    destination = tmp_path / "project"
    if command == "create":
        args = ["create", str(source), str(destination), "--defaults"]
    else:
        args = ["validate", str(source)]
        if location != "child":
            args.append("--offline")

    assert main(args) == 2
    out, err = capsys.readouterr()
    filename = "scaf.yaml" if location == "manifest" else "copier.yaml"
    detail = "invalid YAML" if location == "manifest" else "invalid Copier YAML"
    assert "ScafValidationError:" in err and f"{detail} ({error_type})" in err
    assert filename in err
    assert not re.search(rf"\b{re.escape(value)}\b", out + err)
    assert "Traceback" not in out + err
    assert not destination.exists()


@pytest.fixture(autouse=True)
def no_prompt_render_or_tasks(monkeypatch):
    monkeypatch.setattr(copier_compat, "unsafe_prompt", forbidden)
    monkeypatch.setattr(
        copier_compat.Copier81Compatibility, "collect_answers", forbidden
    )
    for entry in (
        "_ask",
        "run_copy",
        "_render_folder",
        "_render_string",
        "_execute_tasks",
    ):
        monkeypatch.setattr(Worker, entry, forbidden)
    monkeypatch.setattr(Template, "render", forbidden)


@pytest.fixture
def resolution_scratch(tmp_path, monkeypatch):
    root = tmp_path / "temporary"
    root.mkdir()
    monkeypatch.setenv("TMPDIR", str(root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    yield
    assert not list(root.iterdir())


@pytest.mark.parametrize("unknown_key", [False, True])
def test_online_loads_trusted_questions_at_selected_child_ref_without_rendering(
    tmp_path, isolate_git_config, monkeypatch, capsys, resolution_scratch, unknown_key
):
    extension_marker = tmp_path / "extension-imported"
    module_name = f"validate_fixture_ext_{unknown_key}"
    (tmp_path / f"{module_name}.py").write_text(
        "from pathlib import Path\n"
        "from jinja2.ext import Extension\n"
        f"Path({str(extension_marker)!r}).touch()\n"
        "class FixtureExtension(Extension):\n    pass\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    check_unsafe = Worker._check_unsafe

    def require_trust(worker, mode):
        assert worker.unsafe is True
        return check_unsafe(worker, mode)

    monkeypatch.setattr(Worker, "_check_unsafe", require_trust)
    child = create_copier_template(
        tmp_path / "child",
        {
            "declared": {"type": "str"},
            "unanswered": {"type": "str"},
            "_jinja_extensions": [f"{module_name}.FixtureExtension"],
        },
    )
    create_tag(child, "v1.0.0", "HEAD")
    commit_files(child, {"copier.yaml": "head_only: true\n"}, "Replace questions")
    extra = create_copier_template(tmp_path / "extra", {})
    parent = make_parent(
        tmp_path / "parent",
        {
            "dependencies": [
                {
                    "name": "zeta",
                    "repo": "../child",
                    "ref": "v1.0.0",
                    "answers": {
                        ("head_only" if unknown_key else "declared"): "{{ undefined }}"
                    },
                },
                {"name": "alpha", "repo": extra.as_uri()},
            ]
        },
        {"required": {"type": "str"}},
        git=True,
    )
    head = git(parent, "rev-parse", "HEAD")
    monkeypatch.chdir(tmp_path)

    code = main(["validate", "parent"])
    output = capsys.readouterr()
    assert extension_marker.exists()
    if unknown_key:
        assert code == 2
        assert output.out == ""
        assert output.err.startswith("ScafValidationError: ")
        assert "zeta" in output.err and "head_only" in output.err
    else:
        assert code == 0
        assert output.err == ""
        assert output.out.splitlines()[0] == (
            f"Scaf Validation — {parent} — working copy at {head} with no uncommitted changes"
        )
        assert output.out.index("\n  zeta\n") < output.out.index("\n  alpha\n")
        assert "answers expressions for zeta" in output.out
        assert "scaf preview" in output.out


@pytest.mark.parametrize("file_url", [False, True], ids=["local-path", "file-url"])
def test_online_loads_parent_config_only_once(
    tmp_path, isolate_git_config, copier_config_loads, file_url
):
    parent = make_parent(
        tmp_path / "parent", {}, {"required": {"type": "str"}}, git=True
    )
    locator = parent.as_uri() if file_url else str(parent)
    assert main(["validate", locator]) == 0
    assert len(copier_config_loads) == 1


def test_offline_only_reads_local_parent(tmp_path, monkeypatch, capsys):
    make_parent(
        tmp_path / "parent",
        {
            "dependencies": [
                {
                    "name": "zeta",
                    "repo": "gh:example/child",
                    "answers": {"key": "{{ x }}"},
                },
                {"name": "alpha", "repo": "../absent-child"},
            ],
        },
        {"_jinja_extensions": ["nonexistent.FixtureExtension"]},
    )
    monkeypatch.setattr(GitClient, "clone", forbidden)
    monkeypatch.setattr(vcs, "clone", forbidden)
    monkeypatch.setattr(jinja2.environment, "import_string", forbidden)
    monkeypatch.chdir(tmp_path)

    assert main(["validate", "parent", "--offline"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines()[0] == (
        f"Scaf Validation — {tmp_path / 'parent'} — working copy, not a Git repository"
    )
    children, deferred = output.out.split("Deferred checks:\n")
    assert children.index("\n  zeta\n") < children.index("\n  alpha\n")
    checks = deferred.splitlines()
    assert checks == sorted(checks)
    assert "  child source and answer keys for alpha" in checks
    assert "  child source and answer keys for zeta" in checks
    assert "  answers expressions for zeta" in checks
    assert "  parent clean-tree and commit selection" not in checks


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ([], "must be a mapping"),
        ({"mystery": 1}, "Unknown scaf.yaml field"),
        ({"dependencies": [{"name": "child"}]}, "repo"),
        ({"compose": {"../README.md": {"strategy": "render"}}}, "compose path"),
        (
            {"compose": {"README.md": {"strategy": "mystery"}}},
            "Unknown compose strategy",
        ),
        (
            {"compose": {"README.md": {"strategy": "prefer", "source": "unknown"}}},
            "unknown child",
        ),
        (
            {
                "_min_scaf_version": "9999.0.0",
                "dependencies": [{"name": "child", "repo": "../absent-child"}],
            },
            "9999.0.0",
        ),
    ],
)
def test_both_modes_reject_invalid_manifest(
    tmp_path, isolate_git_config, capsys, offline, invalid, message
):
    parent = make_parent(tmp_path / "parent", invalid, git=not offline)
    args = ["validate", str(parent), *(["--offline"] if offline else [])]
    assert main(args) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafValidationError: ")
    assert message in error


@pytest.mark.parametrize("offline", [False, True])
def test_both_modes_require_parent_subdirectory(
    tmp_path, isolate_git_config, capsys, offline
):
    parent = make_parent(
        tmp_path / "parent", {}, {"_subdirectory": "wrong"}, git=not offline
    )
    assert main(["validate", str(parent), *(["--offline"] if offline else [])]) == 2
    assert capsys.readouterr().err.startswith(
        "ScafValidationError: Set _subdirectory: template"
    )


@pytest.mark.parametrize(
    "locator",
    [
        "gh:example/parent",
        "gl:example/parent",
        "file:///parent",
        "git+./parent",
        "git+https://example.com/parent",
        "git@example.com:parent",
        "missing",
    ],
)
def test_offline_requires_local_parent(tmp_path, monkeypatch, capsys, locator):
    make_parent(tmp_path / "parent", {})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(GitClient, "_run", forbidden)
    assert main(["validate", locator, "--offline"]) == 2
    assert capsys.readouterr().err.startswith(
        "ScafValidationError: --offline needs a local parent path"
    )


@pytest.mark.parametrize("offline", [False, True])
def test_validate_requires_manifest(tmp_path, isolate_git_config, capsys, offline):
    parent = create_copier_template(tmp_path / "parent", {"_subdirectory": "template"})
    assert main(["validate", str(parent), *(["--offline"] if offline else [])]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafValidationError: ") and "scaf.yaml" in error


@pytest.mark.parametrize("change", ["unstaged", "staged", "committed"])
def test_online_rejects_duplicate_in_local_parent_after_tag(
    tmp_path, isolate_git_config, monkeypatch, capsys, change
):
    parent = make_parent(tmp_path / "parent", {}, git=True)
    create_tag(parent, "v1.0.0", "HEAD")
    manifest = yaml.safe_dump(
        {"dependencies": [{"name": "child", "repo": "../child"}] * 2}
    )
    if change == "committed":
        commit_files(parent, {"scaf.yaml": manifest}, "Add duplicate dependency")
    else:
        (parent / "scaf.yaml").write_text(manifest)
        if change == "staged":
            git(parent, "add", "scaf.yaml")
    monkeypatch.chdir(tmp_path)

    assert main(["validate", "./parent"]) == 2
    assert "Duplicate dependency name 'child'" in capsys.readouterr().err


@pytest.mark.parametrize("offline", [False, True])
def test_validate_checks_dirty_working_copy_and_resolves_child_from_parent(
    tmp_path, isolate_git_config, capsys, resolution_scratch, offline
):
    parent = make_parent(tmp_path / "parent", {}, git=True)
    head = git(parent, "rev-parse", "HEAD")
    create_copier_template(tmp_path / "child", {"declared": {"type": "str"}})
    manifest = {
        "dependencies": [
            {"name": "child", "repo": "../child", "answers": {"declared": "value"}}
        ]
    }
    (parent / "scaf.yaml").write_text(yaml.safe_dump(manifest))

    assert main(["validate", str(parent), *(["--offline"] if offline else [])]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines()[0] == (
        f"Scaf Validation — {parent} — working copy at {head} with uncommitted changes"
    )
    assert "\n  child\n" in output.out
    assert ("child source and answer keys" in output.out) == offline


@pytest.mark.parametrize("flag", ["assume-unchanged", "skip-worktree"])
def test_validate_reports_hidden_manifest_change(
    tmp_path, isolate_git_config, capsys, flag
):
    parent = make_parent(tmp_path / "parent", {}, git=True)
    head = git(parent, "rev-parse", "HEAD")
    git(parent, "update-index", f"--{flag}", "scaf.yaml")
    (parent / "scaf.yaml").write_text("dependencies: []\n")
    assert not git(parent, "status", "--porcelain")

    assert main(["validate", str(parent), "--offline"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines()[0] == (
        f"Scaf Validation — {parent} — working copy at {head} with uncommitted changes"
    )


def test_validate_reports_unknown_when_sparse_status_is_empty(
    tmp_path, isolate_git_config, capsys
):
    parent = make_parent(tmp_path / "parent", {}, git=True)
    head = commit_files(parent, {"excluded/file": "content\n"}, "Add excluded file")
    git(parent, "sparse-checkout", "set", "--cone", "template")
    assert not (parent / "excluded/file").exists()
    assert not git(parent, "status", "--porcelain")

    assert main(["validate", str(parent), "--offline"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines()[0] == (
        f"Scaf Validation — {parent} — working copy at {head}, Git status unavailable"
    )


@pytest.mark.parametrize(
    ("offline", "child_locator"),
    [(False, "absolute"), (False, "relative"), (False, "file"), (True, "absolute")],
)
def test_non_git_local_parent_validates(
    tmp_path, isolate_git_config, capsys, offline, child_locator
):
    child = create_copier_template(tmp_path / "child", {"declared": {"type": "str"}})
    repo = {"absolute": str(child), "relative": "../child", "file": child.as_uri()}[
        child_locator
    ]
    parent = make_parent(
        tmp_path / "parent",
        {
            "dependencies": [
                {"name": "child", "repo": repo, "answers": {"declared": "value"}}
            ]
        },
    )

    assert main(["validate", str(parent), *(["--offline"] if offline else [])]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines()[0] == (
        f"Scaf Validation — {parent} — working copy, not a Git repository"
    )
    assert ("child source and answer keys for child" in output.out) == offline


@pytest.mark.parametrize("form", ["file", "git+file", "git+path"])
def test_remote_uses_highest_release_tag_and_reports_ref_and_commit(
    tmp_path, isolate_git_config, capsys, form
):
    parent = make_parent(tmp_path / "parent", {"unknown": True}, git=True)
    create_tag(parent, "v2.0.0", "HEAD")
    release = commit_files(parent, {"scaf.yaml": "{}\n"}, "Fix manifest")
    create_tag(parent, "v10.0.0", release)
    commit_files(parent, {"scaf.yaml": "invalid HEAD manifest\n"}, "Change manifest")
    create_tag(parent, "v11.0.0rc1", "HEAD")
    (parent / "untracked").touch()
    locator = {
        "file": parent.as_uri(),
        "git+file": f"git+{parent.as_uri()}",
        "git+path": f"git+{parent}",
    }[form]

    assert main(["validate", locator]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines()[0] == (
        f"Scaf Validation — {locator} — ref v10.0.0 (default), commit {release}"
    )


def test_local_parent_needs_no_existing_head(tmp_path, isolate_git_config, capsys):
    parent = make_parent(tmp_path / "parent", {})
    git(parent, "init")

    assert main(["validate", str(parent)]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines()[0] == (
        f"Scaf Validation — {parent} — working copy with no HEAD commit and uncommitted changes"
    )


def test_online_loads_working_copy_questions_and_reports_missing_extension(
    tmp_path, isolate_git_config, capsys, resolution_scratch
):
    parent = make_parent(tmp_path / "parent", {}, git=True)
    create_tag(parent, "v1.0.0", "HEAD")
    (parent / "copier.yaml").write_text(
        "_subdirectory: template\n_jinja_extensions: [nonexistent.FixtureExtension]\n"
    )
    assert main(["validate", str(parent)]) == 2
    assert capsys.readouterr().err.startswith(
        "ScafTemplateError: Copier could not load"
    )


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("filename", ["scaf.yaml", "copier.yaml"])
def test_local_parent_rejects_symlinked_config(tmp_path, capsys, filename, offline):
    parent = make_parent(tmp_path / "parent", {})
    config = parent / filename
    target = config.rename(parent / "config-target.yaml")
    config.symlink_to(target.name)

    assert main(["validate", str(parent), *(["--offline"] if offline else [])]) == 2
    assert filename in capsys.readouterr().err


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("include_kind", ["sibling", "symlink"])
def test_local_parent_rejects_outside_include(tmp_path, capsys, include_kind, offline):
    (tmp_path / "outside.yaml").write_text("_subdirectory: template\n")
    parent = make_parent(tmp_path / "parent", {})
    if include_kind == "symlink":
        (parent / "link").symlink_to(tmp_path, target_is_directory=True)
    include = "../outside.yaml" if include_kind == "sibling" else "link/*.yaml"
    (parent / "copier.yaml").write_text(f"!include {include}\n")

    assert main(["validate", str(parent), *(["--offline"] if offline else [])]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafValidationError: ")
    assert include in error and "copier.yaml" in error


def test_online_rejects_absolute_include_for_child_question(
    tmp_path, isolate_git_config, capsys
):
    outside = tmp_path / "outside.yaml"
    outside.write_text("external_question: value\n")
    create_copier_template(
        tmp_path / "child", {}, {"copier.yaml": f"!include {outside}\n"}
    )
    parent = make_parent(
        tmp_path / "parent",
        {
            "dependencies": [
                {
                    "name": "child",
                    "repo": "../child",
                    "answers": {"external_question": "value"},
                }
            ]
        },
        git=True,
    )

    assert main(["validate", str(parent)]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafValidationError: ")
    assert str(outside) in error and "copier.yaml" in error


@pytest.mark.parametrize("offline", [False, True])
def test_validation_accepts_nested_in_root_includes(
    tmp_path, isolate_git_config, capsys, offline
):
    parent = create_copier_template(
        tmp_path / "parent",
        {},
        {
            "scaf.yaml": "{}\n",
            "copier.yaml": "!include [config/*.yaml]\n",
            "config/parent.yaml": "!include settings/settings.yaml\n",
            "settings/settings.yaml": "_subdirectory: template\n",
        },
    )
    assert main(["validate", str(parent), *(["--offline"] if offline else [])]) == 0
    assert capsys.readouterr().err == ""


def test_validate_reports_non_string_question_name(
    tmp_path, isolate_git_config, capsys
):
    parent = create_copier_template(
        tmp_path / "parent",
        {},
        {"scaf.yaml": "{}\n", "copier.yaml": "_subdirectory: template\n42: value\n"},
    )
    assert main(["validate", str(parent)]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafValidationError: ")
    assert "42" in error and "copier.yaml" in error and "Traceback" not in error


def test_recursive_include_matches_copier_with_unrelated_file_symlink(tmp_path, capsys):
    parent = make_parent(tmp_path / "parent", {})
    fragments = parent / "fragments" / "nested"
    fragments.mkdir(parents=True)
    (fragments / "config.yaml").write_text("_subdirectory: template\n")
    outside = tmp_path / "unrelated.txt"
    outside.write_text("Not a config fragment.\n")
    (fragments / "unrelated.txt").symlink_to(outside)
    config = parent / "copier.yaml"
    config.write_text("!include [fragments/**/*.yaml, true]\n")

    assert load_template_config(config)["_subdirectory"] == "template"
    assert main(["validate", str(parent), "--offline"]) == 0
    assert capsys.readouterr().err == ""


def test_recursive_directory_only_include_matches_copier(tmp_path, capsys):
    parent = make_parent(tmp_path / "parent", {})
    fragments = parent / "fragments" / "nested"
    fragments.mkdir(parents=True)
    (fragments / "config.yaml").write_text("_subdirectory: wrong\n")
    config = parent / "copier.yaml"
    config.write_text("_subdirectory: template\n---\n!include [fragments/**/, true]\n")

    assert load_template_config(config)["_subdirectory"] == "template"
    assert main(["validate", str(parent), "--offline"]) == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("directory_symlink", [False, True])
def test_recursive_include_still_rejects_external_directories_and_matches(
    tmp_path, capsys, directory_symlink
):
    parent = make_parent(tmp_path / "parent", {})
    fragments = parent / "fragments"
    fragments.mkdir()
    outside = tmp_path / "external"
    outside.mkdir()
    declarations = outside / "config.yaml"
    declarations.write_text("_subdirectory: template\n")
    if directory_symlink:
        (fragments / "external").symlink_to(outside, target_is_directory=True)
    else:
        (fragments / "external.yaml").symlink_to(declarations)
    (parent / "copier.yaml").write_text("!include [fragments/**/*.yaml, true]\n")

    assert main(["validate", str(parent), "--offline"]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafValidationError: ")
    assert "fragments/**/*.yaml" in error and "is outside" in error
