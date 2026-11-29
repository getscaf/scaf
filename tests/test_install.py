import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parents[1] / "install.sh"


def stub(path, body):
    path.write_text(f"#!{shutil.which('bash')}\n" + body)
    path.chmod(0o755)


def stub_version(bin_dir, command, version):
    stub(bin_dir / command, f"printf '%s\\n' {shlex.quote(f'{command} {version}')}\n")


@pytest.fixture
def installer_env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    # Separate the preinstalled tools from the user-selected destination.
    tools = tmp_path / "existing tools"
    tools.mkdir()
    destination = home / "custom bin"
    env = {
        "HOME": str(home),
        "PATH": os.pathsep.join(map(str, (tools, destination))),
        "PREFERRED_BIN_FOLDER": str(destination),
        "UV_TOOL_DIR": str(home / "tool storage"),
        "SCAF_SCRIPT_BRANCH": "custom/ref",
        "SCAF_TEST_UV_LOG": str(tmp_path / "uv.log"),
        "SCAF_TEST_KUBECTL": str(tmp_path / "kubectl-download"),
    }
    for command in (
        "bash",
        "chmod",
        "cp",
        "cut",
        "grep",
        "head",
        "mkdir",
        "mktemp",
        "mv",
        "rm",
        "tr",
        "uname",
    ):
        (tools / command).symlink_to(shutil.which(command))
    for command, version in {
        "make": "4.0",
        "python3": "3.10.0",
        "docker": "20.0.0",
        "rsync": "3.2.0",
    }.items():
        stub_version(tools, command, version)
    stub(tools / "git", "[ \"$1\" = config ] || printf 'git 2.40.0\\n'\n")
    stub(
        tools / "curl",
        """case "$*" in
    --version) printf 'curl 8.0.0\\n'; exit 0 ;;
    *release/stable.txt) printf 'v1.2.3\\n'; exit 0 ;;
    */bin/*/kubectl*) source="$SCAF_TEST_KUBECTL" ;;
    *) exit 1 ;;
esac
while [ "$#" -gt 1 ]; do
    if [ "$1" = "-o" ] || [ "$1" = "--output" ]; then
        cp "$source" "$2"
        exit $?
    fi
    shift
done
exit 1
""",
    )
    stub(Path(env["SCAF_TEST_KUBECTL"]), '[ "$*" = "version --client" ]\n')
    stub(tools / "kubectl", "exit 1\n")
    for command in ("kind", "tilt"):
        stub(tools / command, "exit 0\n")
    stub(
        tools / "uv",
        """set -eu
printf '%s\\n' "$UV_TOOL_BIN_DIR" "$UV_TOOL_DIR" "$@" > "$SCAF_TEST_UV_LOG"
mkdir -p "$UV_TOOL_BIN_DIR"
printf '#!/bin/sh\\n' > "$UV_TOOL_BIN_DIR/scaf"
chmod +x "$UV_TOOL_BIN_DIR/scaf"
""",
    )
    return env, tools, destination


def run_installer(env, cwd):
    return subprocess.run(
        [shutil.which("bash"), str(INSTALLER)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    ("debug", "bootstrap_kubectl"), [(None, False), ("1", False), (None, True)]
)
def test_installer_maps_preferred_bin_directory_and_installs_selected_ref(
    debug, bootstrap_kubectl, installer_env, tmp_path
):
    env, tools, destination = installer_env
    if debug is not None:
        env["DEBUG"] = debug
    if bootstrap_kubectl:
        (tools / "kubectl").unlink()

    result = run_installer(env, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(env["SCAF_TEST_UV_LOG"]).read_text().splitlines() == [
        str(destination),
        str(Path(env["HOME"]) / "tool storage"),
        "tool",
        "install",
        "--force",
        "git+https://github.com/sixfeetup/scaf.git@custom/ref",
    ]
    assert (destination / "scaf").is_file()
    assert os.access(destination / "scaf", os.X_OK)
    assert not (Path(env["HOME"]) / ".local" / "bin" / "scaf").exists()
    if bootstrap_kubectl:
        assert (destination / "kubectl").is_file()
    assert ("Ensuring bin folder exists" in result.stdout) == (debug is not None)


@pytest.mark.parametrize(
    ("missing", "outdated", "expected"),
    [
        (("bash", "python3"), {}, ["bash", "python3"]),
        (
            (),
            {"make": "3.7", "rsync": "2.6.9"},
            ["make>=3.8 but found 3.7", "rsync>=3.2.0 but found 2.6.9"],
        ),
        (("python3",), {"rsync": "2.6.9"}, ["python3", "rsync>=3.2.0 but found 2.6.9"]),
        ((), {"docker": "unknown"}, ["docker>=19.0 but found "]),
        ((), {"python3": "3.9.0"}, ["python3>=3.10 but found 3.9.0"]),
    ],
)
def test_installer_reports_all_missing_or_outdated_dependencies(
    missing, outdated, expected, installer_env, tmp_path
):
    env, tools, destination = installer_env
    for command in missing:
        (tools / command).unlink()
    for command, version in outdated.items():
        stub_version(tools, command, version)

    result = run_installer(env, tmp_path)

    assert result.returncode == 1, result.stdout + result.stderr
    assert not result.stderr
    summary = result.stdout.split("Please install", 1)[0].splitlines()
    for record in expected:
        assert summary.count(record) == 1, result.stdout
    assert not Path(env["SCAF_TEST_UV_LOG"]).exists()
    assert not (destination / "scaf").exists()
