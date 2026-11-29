import subprocess
from unittest.mock import Mock

import pytest
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, git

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


@pytest.mark.parametrize("use_preferred", [True, False])
def test_uninstall_runs_uv_and_removes_pre_uv_launcher(
    use_preferred, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    if use_preferred:
        bin_dir = tmp_path / "preferred"
        monkeypatch.setenv("PREFERRED_BIN_FOLDER", str(bin_dir))
    else:
        bin_dir = tmp_path / ".local" / "bin"
        monkeypatch.delenv("PREFERRED_BIN_FOLDER", raising=False)
    bin_dir.mkdir(parents=True)
    launcher = bin_dir / "scaf"
    launcher.write_text("pre-uv shell script")
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)

    assert main(["--uninstall"]) == 0

    assert run.call_count == 1
    assert run.call_args.args == (["uv", "tool", "uninstall", "scaf"],)
    assert not launcher.exists()


def test_upgrade_reports_uv_failure_as_cli_error(monkeypatch, capsys):
    monkeypatch.setattr(
        subprocess, "run", Mock(side_effect=FileNotFoundError("uv unavailable"))
    )

    assert main(["--upgrade"]) == 2
    assert "uv unavailable" in capsys.readouterr().err
