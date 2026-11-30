import os
import subprocess
from unittest.mock import Mock

import pytest
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, git
from support.legacy_launchers import V1_0_0, V1_26_2

from scaf_cli.cli import main
from scaf_cli.legacy import normalize_legacy_argv

pytestmark = pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning"
)


@pytest.mark.parametrize(
    ("template_args", "expected"),
    [
        (("./template",), "my_app"),
        (("--defaults", "--vcs-ref", "main", "./template"), "my_app: main"),
    ],
)
def test_legacy_create_preserves_destination_slug_and_options(
    template_args, expected, tmp_path, monkeypatch, isolate_git_config
):
    template = create_copier_template(
        tmp_path / "template",
        {"is_project_slug": "default"},
        {"slug.jinja": "{{ is_project_slug }}"},
    )
    git(template, "tag", "v1.0.0")
    commit_files(
        template,
        {
            "copier.yaml": "is_project_slug: default\nlabel: main\n",
            "slug.jinja": "{{ is_project_slug }}: {{ label }}",
        },
        "Require an additional answer on main",
    )
    monkeypatch.chdir(tmp_path)

    assert main(["my-app", *template_args]) == 0
    assert (tmp_path / "my-app" / "slug").read_text() == expected


@pytest.mark.parametrize("declares_slug", [False, True])
def test_legacy_compose_injects_slug_only_for_declared_question(
    declares_slug, tmp_path, monkeypatch, isolate_git_config
):
    config = {"_subdirectory": "template"}
    if declares_slug:
        config["is_project_slug"] = {"type": "str"}
    create_copier_template(
        tmp_path / "parent",
        config,
        {
            "scaf.yaml": "{}\n",
            "template/slug.jinja": "{{ is_project_slug | default('not declared') }}",
        },
    )
    monkeypatch.chdir(tmp_path)

    assert main(["my-app", "--defaults", "./parent"]) == 0
    assert (tmp_path / "my-app" / "slug").read_text() == (
        "my_app" if declares_slug else "not declared"
    )


def test_legacy_compose_still_validates_explicit_answers(
    tmp_path, monkeypatch, isolate_git_config, capsys
):
    create_copier_template(
        tmp_path / "parent", {"_subdirectory": "template"}, {"scaf.yaml": "{}\n"}
    )
    (tmp_path / "answers.yml").write_text("is_project_slug: my_app\n")
    monkeypatch.chdir(tmp_path)

    assert (
        main(["my-app", "--defaults", "--answers-file", "answers.yml", "./parent"]) == 2
    )
    assert "Parent has unknown questions: 'is_project_slug'" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("choice", "repo"),
    [
        ("1", "https://github.com/sixfeetup/scaf-fullstack-template.git"),
        ("2", "https://github.com/sixfeetup/scaf-aws-lambda-app-template.git"),
        ("invalid", "https://github.com/sixfeetup/scaf-fullstack-template.git"),
    ],
)
@pytest.mark.parametrize("options", [[], ["--defaults", "--vcs-ref", "main"]])
def test_legacy_create_without_template_keeps_chooser(
    choice, repo, options, monkeypatch, capsys
):
    monkeypatch.setattr("builtins.input", lambda prompt: choice)

    invocation = normalize_legacy_argv(["my-app", *options])

    assert invocation.argv == ["create", repo, "my-app", *options]
    assert invocation.injected_answers == {"is_project_slug": "my_app"}
    output = capsys.readouterr().out
    assert "SFU Full Stack Template" in output
    assert "AWS Lambda App Template" in output


@pytest.mark.parametrize("args", [["eject"], ["update", "--child", "tool"]])
def test_omitted_commands_bypass_legacy_normalization(args):
    invocation = normalize_legacy_argv(args)

    assert invocation.argv == args
    assert invocation.injected_answers == {}


@pytest.mark.parametrize(
    "args",
    [
        ["bad/slug", "./template"],
        ["my-app", "./template"],
        ["my-app", "--vcs-ref"],
        ["my-app", "--unknown"],
    ],
)
def test_legacy_errors_return_two_without_prompting(
    args, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "my-app").mkdir()

    assert main(args) == 2
    assert "ScafValidationError:" in capsys.readouterr().err


@pytest.mark.parametrize("preferred", [None, "custom bin"])
def test_upgrade_runs_uv_and_preserves_bin_selection(preferred, monkeypatch):
    if preferred is None:
        monkeypatch.delenv("PREFERRED_BIN_FOLDER", raising=False)
    else:
        monkeypatch.setenv("PREFERRED_BIN_FOLDER", preferred)
    monkeypatch.setenv("UV_TOOL_BIN_DIR", "uv bin")
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)

    assert main(["--upgrade"]) == 0

    assert run.call_count == 1
    assert run.call_args.args == (
        [
            "uv",
            "tool",
            "install",
            "--force",
            "git+https://github.com/sixfeetup/scaf.git@main",
        ],
    )
    assert run.call_args.kwargs["env"]["UV_TOOL_BIN_DIR"] == (preferred or "uv bin")


@pytest.fixture
def legacy_bin(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("PREFERRED_BIN_FOLDER", raising=False)
    completed = subprocess.CompletedProcess(
        ["uv", "tool", "list"], 0, stdout="scaf-other v0.1\n- scaf\n", stderr=""
    )
    monkeypatch.setattr(subprocess, "run", Mock(return_value=completed))
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.parent.mkdir()
    return bin_dir


@pytest.mark.parametrize("location", ["preferred", "default", "symlinked bin"])
def test_uninstall_runs_uv_before_removing_pre_uv_launcher(
    location, tmp_path, monkeypatch, legacy_bin
):
    bin_dir = legacy_bin
    if location == "preferred":
        bin_dir = tmp_path / "preferred"
        monkeypatch.setenv("PREFERRED_BIN_FOLDER", str(bin_dir))
    if location == "symlinked bin":
        target_dir = tmp_path / "dotfiles-bin"
        target_dir.mkdir()
        bin_dir.symlink_to(target_dir, target_is_directory=True)
    else:
        bin_dir.mkdir()
    launcher = bin_dir / "scaf"
    launcher.write_bytes(V1_26_2)

    def run(args, **kwargs):
        assert launcher.read_bytes() == V1_26_2
        stdout = (
            "another v2.0\n- another\nscaf v1.26.2\n- scaf\n"
            if args[-1] == "list"
            else None
        )
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    subprocess.run.side_effect = run

    assert main(["--uninstall"]) == 0

    assert [call.args[0] for call in subprocess.run.call_args_list] == [
        ["uv", "tool", "list"],
        ["uv", "tool", "uninstall", "scaf"],
    ]
    assert not launcher.exists()
    if location == "symlinked bin":
        assert bin_dir.is_symlink()
        assert not (target_dir / "scaf").exists()


@pytest.mark.parametrize("found, expected", [(True, 0), (False, 2)])
def test_uninstall_skips_uv_uninstall_when_scaf_is_not_listed(
    legacy_bin, capsys, found, expected
):
    legacy_bin.mkdir()
    launcher = legacy_bin / "scaf"
    if found:
        launcher.write_bytes(V1_26_2)

    assert main(["--uninstall"]) == expected
    assert not launcher.exists()
    assert subprocess.run.call_count == 1
    assert subprocess.run.call_args.args == (["uv", "tool", "list"],)
    assert ("not installed" in capsys.readouterr().err) == (expected == 2)


@pytest.mark.parametrize("operation", ["list", "uninstall"])
def test_uninstall_reports_uv_failures_even_when_removing_legacy_launcher(
    legacy_bin, capsys, operation
):
    legacy_bin.mkdir()
    launcher = legacy_bin / "scaf"
    launcher.write_bytes(V1_26_2)
    detail = "error: failed to access uv tool directory"

    def run(args, **kwargs):
        if args[2] == operation:
            raise subprocess.CalledProcessError(2, args, stderr=detail + "\n")
        return subprocess.CompletedProcess(args, 0, stdout="scaf v1.26.2\n", stderr="")

    subprocess.run.side_effect = run

    assert main(["--uninstall"]) == 2
    assert not launcher.exists()
    stderr = capsys.readouterr().err
    assert detail in stderr
    assert f"uv tool {operation} failed" in stderr


def test_uninstall_removes_exact_historical_launcher_without_old_help_heading(
    legacy_bin,
):
    legacy_bin.mkdir()
    launcher = legacy_bin / "scaf"
    launcher.write_bytes(V1_0_0)

    assert main(["--uninstall"]) == 0

    assert not launcher.exists()


@pytest.mark.parametrize(
    ("contents", "symlink"),
    [
        (b"#!/usr/bin/env bash\nprintf 'not Scaf'\n", False),
        (
            b"#!/usr/bin/env bash\ncat <<EOF\nScaf - Project scaffolding CLI tool\nEOF\n",
            False,
        ),
        (V1_26_2 + b"# local customization\n", False),
        (V1_26_2, True),
    ],
    ids=["unrelated", "wrapper-with-old-heading", "modified-release", "symlink"],
)
def test_uninstall_keeps_unrecognized_launcher_with_notice(
    contents, symlink, tmp_path, legacy_bin, capsys
):
    legacy_bin.mkdir()
    launcher = legacy_bin / "scaf"
    if symlink:
        target = tmp_path / "target"
        target.write_bytes(contents)
        launcher.symlink_to(target)
    else:
        launcher.write_bytes(contents)

    assert main(["--uninstall"]) == 2

    assert launcher.is_symlink() is symlink
    assert launcher.read_bytes() == contents
    output = capsys.readouterr()
    assert str(launcher) in output.out + output.err


def test_uninstall_uv_tool_without_legacy_launcher_is_quiet(legacy_bin, capsys):
    legacy_bin.mkdir()
    subprocess.run.return_value.stdout = "scaf v1.26.2\n- scaf\n"

    assert main(["--uninstall"]) == 0

    assert subprocess.run.call_count == 2
    assert not (legacy_bin / "scaf").exists()
    output = capsys.readouterr()
    assert not output.out and not output.err


def test_uninstall_keeps_launcher_replaced_between_stat_and_open(
    legacy_bin, monkeypatch, capsys
):
    legacy_bin.mkdir()
    launcher = legacy_bin / "scaf"
    launcher.write_bytes(V1_26_2)
    replacement = legacy_bin / "replacement"
    replacement.write_bytes(V1_26_2)
    real_open = os.open

    def replace_on_open(path, flags, *args, **kwargs):
        if os.fspath(path) in ("scaf", str(launcher)):
            os.replace(replacement, launcher)
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", replace_on_open)
        assert main(["--uninstall"]) == 2

    assert not replacement.exists()
    assert launcher.read_bytes() == V1_26_2
    output = capsys.readouterr()
    assert str(launcher) in output.out + output.err


def test_upgrade_reports_uv_failure_as_cli_error(monkeypatch, capsys):
    monkeypatch.setattr(
        subprocess, "run", Mock(side_effect=FileNotFoundError("uv unavailable"))
    )

    assert main(["--upgrade"]) == 2
    assert "uv unavailable" in capsys.readouterr().err
