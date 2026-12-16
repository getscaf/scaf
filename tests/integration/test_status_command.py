import io
import os
import subprocess
import sys
from pathlib import Path
from shutil import rmtree

import pytest
import yaml
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, git
from support.transaction_projects import fixture_project, put, snapshot

from scaf_cli import status, transaction_fs
from scaf_cli.cli import main
from scaf_cli.errors import ScafTransactionError
from scaf_cli.project_lock import project_lock
from scaf_cli.reports import format_status
from scaf_cli.state_files import serialize_project_state
from scaf_cli.status import status_project
from scaf_cli.transactions import prepare_transaction


@pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
)
@pytest.mark.parametrize("after_update", [False, True], ids=["create", "update"])
def test_status_reports_stored_locks_ownership_and_file_counts_offline(
    tmp_path, isolate_git_config, monkeypatch, capsys, after_update
):
    zebra = create_copier_template(
        tmp_path / "zebra",
        {},
        {
            "kept.txt": "child bytes",
            "discard/a.txt": "excluded a",
            "discard/b.txt": "excluded b",
            "hidden.txt": "suppressed",
        },
    )
    alpha = create_copier_template(tmp_path / "alpha", {}, {})
    parent = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template", "value": "stored-answer-sentinel"},
        {
            "template/parent.txt": "managed-content-sentinel",
            "scaf.yaml": yaml.safe_dump(
                {
                    "dependencies": [
                        {
                            "name": "zebra",
                            "repo": "../zebra",
                            "exclude": ["discard/**"],
                            "suppress": ["hidden.txt", "unmatched.txt"],
                        },
                        {"name": "alpha", "repo": "../alpha", "ref": "v2.0.0"},
                    ]
                }
            ),
        },
    )
    commits = [git(repo, "rev-parse", "HEAD") for repo in (parent, zebra, alpha)]
    git(alpha, "tag", "v2.0.0")
    monkeypatch.chdir(tmp_path)
    assert main(["create", "parent", "project", "--defaults", "--vcs-ref", "main"]) == 0
    capsys.readouterr()
    assert (
        "stored-answer-sentinel"
        in (tmp_path / "project/.scaf/answers/parent.yml").read_text()
    )
    monkeypatch.chdir(tmp_path / "project")
    if after_update:
        commits[1] = commit_files(zebra, {"discard/c.txt": "excluded c"}, "Add output")
        assert main(["update"]) == 0
        capsys.readouterr()
    for repo in (parent, zebra, alpha):
        rmtree(repo)

    def fail_on_process(*args, **kwargs):
        pytest.fail("Status must not spawn subprocesses")

    monkeypatch.setattr(subprocess, "Popen", fail_on_process)
    assert main(["status"]) == 0
    output = capsys.readouterr()
    assert not output.err
    assert all(str(repo) in output.out for repo in (parent, zebra, alpha))
    assert all(commit in output.out for commit in commits)
    assert output.out.index("zebra:") < output.out.index("alpha:")
    assert "stored-answer-sentinel" not in output.out
    assert "managed-content-sentinel" not in output.out

    report = status_project(Path.cwd())
    assert report.parent["selected_ref"] == "main"
    assert [child["selected_ref"] for child in report.children] == ["HEAD", "v2.0.0"]
    assert report.owner_counts == {"parent": 1, "child": 1}
    excluded_count = 3 if after_update else 2
    assert (report.excluded_count, report.suppressed_count) == (excluded_count, 1)
    assert f"Excluded files: {excluded_count}" in output.out
    assert "Suppressed files: 1" in output.out
    assert report.local_changes == ()


@pytest.mark.parametrize("change", ["content", "mode"])
def test_status_reports_changes_and_deletions_in_path_order(
    tmp_path, monkeypatch, capsys, change
):
    fixture_project(tmp_path)
    (tmp_path / "old.txt").unlink()
    edited = tmp_path / "existing/update"
    if change == "mode":
        edited.chmod(0o651)  # Only the owner execute bit matters to Git.
    else:
        edited.write_bytes(b"private-edited-content")
    monkeypatch.chdir(tmp_path)

    assert main(["status"]) == 0
    output = capsys.readouterr().out
    assert "'existing/update': modified locally" in output
    assert "'old.txt': deleted locally" in output
    assert output.index("'existing/update'") < output.index("'old.txt'")
    assert "private-edited-content" not in output


def test_status_reports_unsafe_paths_without_opening_either_sentinel(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "project"
    root.mkdir()
    fixture_project(root)
    outside_file = put(tmp_path, "sentinel", b"private-file", 0o644)
    outside_nested = put(tmp_path, "outside/update", b"private-nested", 0o644)
    (root / "old.txt").unlink()
    (root / "old.txt").symlink_to(outside_file)
    rmtree(root / "existing")
    (root / "existing").symlink_to(outside_nested.parent, target_is_directory=True)
    sentinels = [outside_file.stat(), outside_nested.stat()]
    system_open, stream_open = os.open, io.open

    def reject_sentinel(path, dir_fd=None):
        try:
            entry = os.stat(path, dir_fd=dir_fd)
        except FileNotFoundError:
            return
        assert not any(os.path.samestat(entry, sentinel) for sentinel in sentinels)

    def checked_system_open(path, flags, mode=0o777, *, dir_fd=None):
        reject_sentinel(path, dir_fd)
        return system_open(path, flags, mode, dir_fd=dir_fd)

    def checked_stream_open(path, *args, **kwargs):
        reject_sentinel(path)
        return stream_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", checked_system_open)
    monkeypatch.setattr(io, "open", checked_stream_open)
    monkeypatch.chdir(root)
    assert main(["status"]) == 0
    output = capsys.readouterr().out
    assert "'existing/update': unsafe" in output
    assert "'old.txt': unsafe" in output


def test_status_rejects_root_replacement_without_reading_replacement_files(
    tmp_path, monkeypatch
):
    root = tmp_path / "project"
    root.mkdir()
    fixture_project(root)
    original_file = (root / "old.txt").stat()
    replacement = tmp_path / "replacement"
    replacement_file = put(replacement, "old.txt", b"wrong project", 0o640).stat()
    original_load = status.load_locked_project_state
    original_read = transaction_fs.read_file_at
    scanned = []

    def load_then_replace(project_root):
        state = original_load(project_root)
        root.rename(tmp_path / "moved")
        replacement.rename(root)
        return state

    def record_reads(parent_fd, name, entry):
        scanned.append(entry)
        return original_read(parent_fd, name, entry)

    monkeypatch.setattr(status, "load_locked_project_state", load_then_replace)
    monkeypatch.setattr(transaction_fs, "read_file_at", record_reads)

    with pytest.raises(ScafTransactionError, match="verify project lock"):
        status_project(root)
    assert any(os.path.samestat(entry, original_file) for entry in scanned)
    assert not any(os.path.samestat(entry, replacement_file) for entry in scanned)


def test_status_escapes_source_control_characters_only_in_formatted_output(tmp_path):
    fixture_project(tmp_path)
    lock_file = tmp_path / ".scaf/lock.yml"
    lock = yaml.safe_load(lock_file.read_text())
    repo = str(tmp_path / "local\nrepo")
    ref = "selected\tref\x1b"
    lock["parent"].update(repo=repo, selected_ref=ref)
    lock_file.write_text(yaml.safe_dump(lock))

    report = status_project(tmp_path)
    assert report.parent["repo"] == repo
    assert report.parent["selected_ref"] == ref
    parent_row = next(
        line
        for line in format_status(report).splitlines()
        if line.startswith("Parent:")
    )
    assert r"local\nrepo" in parent_row
    assert r"selected\tref\x1b" in parent_row
    assert report.parent["commit"] in parent_row


def test_status_recovers_prepared_update_before_reporting(
    tmp_path, monkeypatch, capsys
):
    previous, plan = fixture_project(tmp_path)
    original = snapshot(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        put(tmp_path, "existing/update", b"replacement", 0o640)
        for name, content in serialize_project_state(plan.result_state).items():
            (tmp_path / ".scaf" / name).write_bytes(content)
    monkeypatch.chdir(tmp_path)

    assert main(["status"]) == 0
    output = capsys.readouterr().out
    assert "ref old" in output
    assert "parent: 2" in output
    assert "existing/update" not in output
    assert "old.txt" not in output
    assert not transaction.journal_root.exists()
    assert snapshot(tmp_path) == original


def test_status_does_not_report_when_recovery_fails(tmp_path, monkeypatch, capsys):
    previous, plan = fixture_project(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
    (transaction.journal_root / "operations.json").write_text("invalid json")
    # A read attempted before recovery would fail with a state error instead.
    (tmp_path / ".scaf/state.json").unlink()
    monkeypatch.chdir(tmp_path)

    assert main(["status"]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "ScafTransactionError:" in output.err
    assert transaction.journal_root.is_dir()


def test_status_in_another_process_cannot_recover_a_held_project(tmp_path):
    previous, plan = fixture_project(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        before = snapshot(transaction.journal_root)
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                """
from pathlib import Path
from scaf_cli.errors import ScafTransactionError
from scaf_cli.status import status_project
try:
    status_project(Path.cwd())
except ScafTransactionError as error:
    assert 'another' in str(error).lower() and 'scaf.lock' in str(error)
else:
    raise AssertionError('status ran despite another process holding the lock')
""",
            ],
            cwd=tmp_path,
            timeout=8,
            capture_output=True,
            text=True,
        )
        assert child.returncode == 0, child.stderr
        assert transaction.journal_root.is_dir()
        assert snapshot(transaction.journal_root) == before


@pytest.mark.parametrize(
    "damage, error_class, location",
    [
        ("missing metadata", "ScafValidationError", "Compose project root"),
        ("missing state", "ScafValidationError", "state.json"),
        ("malformed answer", "ScafValidationError", "parent.yml"),
    ],
)
def test_status_rejects_missing_or_invalid_state(
    tmp_path, monkeypatch, capsys, damage, error_class, location
):
    if damage != "missing metadata":
        fixture_project(tmp_path)
    if damage == "missing state":
        (tmp_path / ".scaf/state.json").unlink()
    if damage == "malformed answer":
        (tmp_path / ".scaf/answers/parent.yml").write_text(
            'value: "private-malformed-answer\n'
        )
    monkeypatch.chdir(tmp_path)

    assert main(["status"]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert error_class in output.err
    assert location in output.err
    assert "private-malformed-answer" not in output.err
    assert "Traceback" not in output.err
