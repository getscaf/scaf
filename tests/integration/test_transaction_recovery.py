import json
import os
import select
import signal
import subprocess
import sys
import tempfile

import pytest
from support.copier_templates import create_copier_template
from support.failing_file_ops import FailingFileOps
from support.git_repositories import commit_files
from support.transaction_projects import (
    fixture_project,
    load_prepared_journal,
    load_project_state,
    managed,
    put,
    snapshot,
    state,
)

from scaf_cli import transaction_fs
from scaf_cli.cli import main
from scaf_cli.errors import ScafTransactionError
from scaf_cli.git_client import GitClient
from scaf_cli.journal import Journal, Operation, write_journal
from scaf_cli.paths import path_key
from scaf_cli.project_lock import project_lock, require_project_lock
from scaf_cli.recovery import recover_transactions
from scaf_cli.state_files import serialize_project_state, write_project_state
from scaf_cli.transaction_fs import FileSnapshot
from scaf_cli.transaction_state import candidate_state, capture_live_state
from scaf_cli.transactions import prepare_transaction

pytestmark = pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
)


def test_tmp_and_partial_terminal_journals_receive_cleanup_only(tmp_path):
    fixture_project(tmp_path)
    original = snapshot(tmp_path)
    root = tmp_path / ".scaf/transactions"
    for name in (".aa.tmp", "bb.committed", "cc.aborted"):
        put(root, f"{name}/operations.json", b"not complete JSON", 0o600)
    with project_lock(tmp_path):
        recover_transactions(tmp_path)
    assert not list(root.iterdir())
    assert snapshot(tmp_path) == original


def test_reverse_rollback_retains_nonempty_and_preexisting_directories(tmp_path):
    previous, plan = fixture_project(tmp_path)
    with project_lock(tmp_path):
        original = snapshot(tmp_path)
        transaction = prepare_transaction(tmp_path, plan, previous)
        put(tmp_path, ".github/workflows/ci.yml", b"new bytes", 0o644)
        put(tmp_path, ".github/notes", b"unmanaged", 0o600)
        put(tmp_path, "existing/update", b"replacement", 0o640)
        (tmp_path / "old.txt").unlink()
        # Left after a kill between writing a same-directory temporary and rename.
        put(
            tmp_path,
            f".github/workflows/.{transaction.identifier}.2.scaf-tmp",
            b"partial",
            0o600,
        )
        # Restoring a deletion also creates a scratch file, which recovery
        # must replace if a previous rollback crashed before the rename.
        put(
            tmp_path, f".{transaction.identifier}.4.scaf-tmp", b"partial restore", 0o600
        )
        recover_transactions(tmp_path)
        recover_transactions(tmp_path)
    assert not (tmp_path / ".github/workflows").exists()
    assert (tmp_path / "existing").is_dir()
    assert snapshot(tmp_path) == {**original, ".github/notes": (b"unmanaged", 0o600)}


@pytest.fixture
def case_insensitive_scratch_lookup(monkeypatch):
    """Model scratch lookups independently of the host filesystem."""
    lstat, unlink, replace = os.lstat, os.unlink, os.replace

    def resolve(name, fd):
        if fd is not None and str(name).endswith(".scaf-tmp"):
            entries = os.listdir(fd)
            if name not in entries:
                return next(
                    (entry for entry in entries if path_key(entry) == name), name
                )
        return name

    def lstat_at(name, *, dir_fd=None):
        return lstat(resolve(name, dir_fd), dir_fd=dir_fd)

    def unlink_at(name, *, dir_fd=None):
        unlink(resolve(name, dir_fd), dir_fd=dir_fd)

    def replace_at(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        replace(
            resolve(src, src_dir_fd), dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd
        )

    monkeypatch.setattr(os, "lstat", lstat_at)
    monkeypatch.setattr(os, "unlink", unlink_at)
    monkeypatch.setattr(os, "replace", replace_at)


def test_cold_recovery_preserves_renamed_scratch(
    tmp_path, case_insensitive_scratch_lookup
):
    previous, plan = fixture_project(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
    scratch = transaction_fs.scratch_name(transaction.identifier, 3)
    original = put(tmp_path, f"existing/{scratch}", b"partial", 0o600)
    renamed = original.rename(original.with_name(scratch.upper()))

    with project_lock(tmp_path):
        with pytest.raises(ScafTransactionError, match="collides with existing"):
            recover_transactions(tmp_path)
    assert renamed.read_bytes() == b"partial"
    assert transaction.journal_root.is_dir()


@pytest.mark.parametrize(
    "path,content,mode",
    [
        ("existing/update", b"unrelated edit", 0o751),
        ("existing/update", b"replacement", 0o711),
        ("old.txt", b"unexpected delete target", 0o640),
        (".github/workflows/ci.yml", b"unrelated new file", 0o644),
        (".scaf/answers/parent.yml", b"value: private-external\n", 0o644),
    ],
)
def test_restart_rollback_preserves_conflicting_files(tmp_path, path, content, mode):
    previous, plan = fixture_project(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
    target = put(tmp_path, path, content, mode)
    original = (target.read_bytes(), target.stat().st_mode)
    with project_lock(tmp_path):
        for _ in range(2):
            with pytest.raises(ScafTransactionError, match=path) as failure:
                recover_transactions(tmp_path)
            assert content.decode().strip() not in str(failure.value)
            assert transaction.journal_root.is_dir()
            assert (target.read_bytes(), target.stat().st_mode) == original


def test_restart_rollback_does_not_rewrite_files_already_at_before_state(tmp_path):
    previous, plan = fixture_project(tmp_path)
    paths = [tmp_path / path for path in snapshot(tmp_path)]
    identity = [path.stat().st_ino for path in paths]
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
    with project_lock(tmp_path):
        recover_transactions(tmp_path)
    assert not transaction.journal_root.exists()
    assert [path.stat().st_ino for path in paths] == identity


def test_recovery_requires_held_lock(tmp_path):
    previous, plan = fixture_project(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
    with pytest.raises(ScafTransactionError, match="lock"):
        recover_transactions(tmp_path)
    assert transaction.journal_root.is_dir()


def python(code, path, **kwargs):
    return subprocess.run(
        [sys.executable, "-c", code, str(path)], check=True, timeout=8, **kwargs
    )


def test_process_lock_blocks_other_process_until_owner_dies_then_recovers(tmp_path):
    previous, plan = fixture_project(tmp_path)
    lock = tmp_path / ".scaf/scaf.lock"
    assert not lock.exists()
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
    inode = lock.stat().st_ino
    original = snapshot(tmp_path)
    put(tmp_path, "existing/update", b"replacement", 0o640)
    partial = snapshot(tmp_path)
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
from scaf_cli.project_lock import project_lock
import os, sys
with project_lock(Path(sys.argv[1])):
    print('ready', flush=True)
    sys.stdin.readline()
    os._exit(0)
""",
            str(tmp_path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        try:
            assert select.select([holder.stdout], [], [], 5)[0]
            assert holder.stdout.readline().strip() == "ready"
            python(
                """
from pathlib import Path
from scaf_cli.errors import ScafTransactionError
from scaf_cli.project_lock import project_lock
from scaf_cli.recovery import recover_transactions
import sys
try:
    with project_lock(Path(sys.argv[1])):
        recover_transactions(Path(sys.argv[1]))
except ScafTransactionError as error:
    assert 'scaf.lock' in str(error) and 'another' in str(error).lower()
else:
    raise AssertionError('locked project was acquired')
""",
                tmp_path,
            )
            assert transaction.journal_root.exists()
            assert snapshot(tmp_path) == partial
            holder.communicate("exit\n", timeout=5)
            assert holder.returncode == 0
        finally:
            if holder.poll() is None:
                holder.kill()
    python(
        """
from pathlib import Path
from scaf_cli.project_lock import project_lock
from scaf_cli.recovery import recover_transactions
import sys
root = Path(sys.argv[1])
with project_lock(root):
    recover_transactions(root)
""",
        tmp_path,
    )
    assert not transaction.journal_root.exists()
    assert snapshot(tmp_path) == original
    assert os.stat(lock).st_ino == inode


@pytest.mark.parametrize("tighten", [False, True], ids=["restore", "tightened-mode"])
def test_status_recovers_interrupted_commit_only_if_mode_matches(tmp_path, tighten):
    previous, plan = fixture_project(tmp_path)
    original = snapshot(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
    killed = subprocess.run(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
from scaf_cli import transaction_fs
from scaf_cli.project_lock import project_lock
from scaf_cli.transactions import PreparedTransaction, commit_transaction
import os, signal, sys
class ExitAfterDelete(transaction_fs.FileOps):
    def unlink(self, name, *, dir_fd, path):
        super().unlink(name, dir_fd=dir_fd, path=path)
        if name == 'old.txt':
            os.kill(os.getpid(), signal.SIGKILL)
transaction_fs.file_ops = ExitAfterDelete()
root, journal = map(Path, sys.argv[1:])
with project_lock(root):
    commit_transaction(PreparedTransaction(journal.stem, root, journal))
""",
            str(tmp_path),
            str(transaction.journal_root),
        ],
        check=False,
        timeout=8,
    )
    assert killed.returncode == -signal.SIGKILL
    assert transaction.journal_root.is_dir()
    assert not (tmp_path / "old.txt").exists()
    target = tmp_path / "existing/update"
    assert target.read_bytes() == b"replacement"
    if tighten:
        target.chmod(0o600)
    interrupted = snapshot(tmp_path)

    status = subprocess.run(
        [sys.executable, "-m", "scaf_cli", "status"],
        cwd=tmp_path,
        check=False,
        timeout=8,
        capture_output=True,
        text=True,
    )
    if tighten:
        assert status.returncode == 2, status.stderr
        assert "existing/update" in status.stderr
        assert "neither the original nor the candidate" in status.stderr
        assert "replacement" not in status.stderr
        assert transaction.journal_root.is_dir()
        assert snapshot(tmp_path) == interrupted
    else:
        assert status.returncode == 0, status.stderr
        assert snapshot(tmp_path) == original
        assert not transaction.journal_root.exists()


@pytest.mark.parametrize(
    "damage",
    [
        "version",
        "top field",
        "op field",
        "metadata field",
        "op kind",
        "duplicate id",
        "unsafe path",
        "metadata path",
        "bad backup",
        "duplicate JSON key",
        "symlink backup",
        "symlink state",
        "missing backup",
        "lost prior state",
        "obsolete absence flag",
    ],
)
def test_invalid_journal_blocks_recovery_without_touching_project(tmp_path, damage):
    previous, plan = fixture_project(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        root = transaction.journal_root
        op_file = root / "operations.json"
        record = json.loads(op_file.read_bytes())
        if damage == "version":
            record["schema_version"] = 2
        elif damage == "top field":
            record["unexpected"] = 1
        elif damage == "op field":
            record["operations"][0]["unexpected"] = 1
        elif damage == "metadata field":
            record["metadata"]["unexpected"] = 1
        elif damage == "op kind":
            record["operations"][0]["kind"] = "bad-kind"
        elif damage == "duplicate id":
            record["operations"][1]["id"] = 0
        elif damage == "unsafe path":
            record["operations"][0]["path"] = "../outside"
        elif damage == "metadata path":
            record["operations"][0]["path"] = ".scaf/transactions"
        elif damage == "bad backup":
            record["operations"][-1]["backup"] = "backups/../3"
        elif damage in {"missing backup", "symlink backup"}:
            target = root / "backups/4"
            target.unlink()
            if damage == "symlink backup":
                target.symlink_to(tmp_path / "old.txt")
        elif damage == "symlink state":
            target = root / "previous-state/state.json"
            target.unlink()
            target.symlink_to(tmp_path / ".scaf/state.json")
        elif damage in {"lost prior state", "obsolete absence flag"}:
            for path in (root / "previous-state").rglob("*"):
                if path.is_file():
                    path.unlink()
            if damage == "obsolete absence flag":
                record["metadata"]["previous_state_absent"] = True
        raw = json.dumps(record)
        if damage == "duplicate JSON key":
            raw = raw.replace(
                '"schema_version": 1', '"schema_version": 1, "schema_version": 1'
            )
        op_file.write_text(raw)
        original = snapshot(tmp_path)
        with pytest.raises(ScafTransactionError):
            recover_transactions(tmp_path)
        assert transaction.journal_root.is_dir()
        with pytest.raises(ScafTransactionError, match="Recover existing"):
            prepare_transaction(tmp_path, plan, previous)
    assert snapshot(tmp_path) == original


@pytest.mark.parametrize("location", ["outside", "direct", "nested"])
def test_persisted_directory_move_requires_new_descendant_writes(
    tmp_path, monkeypatch, capsys, location
):
    old, new = "Docs", "docs"
    backed = {
        "outside": "docs2/managed",
        "direct": "docs/managed",
        "nested": "docs/sub/managed",
    }[location]
    prior = backed if location == "outside" else old + backed[len(new) :]
    was = FileSnapshot(b"previous", 0o644)
    now = FileSnapshot(b"candidate", 0o644)
    put(tmp_path, prior, was.content, was.mode)
    original = put(tmp_path, f"{old}/guide", was.content, was.mode)
    old_file = original.stat()
    old_dir = (tmp_path / old).stat()
    previous = state(
        "old",
        managed(prior, was.content, was.mode),
        managed(f"{old}/guide", was.content, was.mode),
    )
    result = state(
        "new",
        managed(backed, now.content, now.mode),
        managed(f"{new}/guide", now.content, now.mode),
    )
    write_project_state(tmp_path, previous)
    before = snapshot(tmp_path)

    # Simulate a crash after the delete, directory move and writes. A backed
    # descendant would reappear during rollback, blocking the reverse move.
    original.unlink()
    scratch = tmp_path / "relocating"
    (tmp_path / old).rename(scratch)
    scratch.rename(tmp_path / new)
    put(tmp_path, f"{new}/guide", now.content, now.mode)
    put(tmp_path, backed, now.content, now.mode)

    identifier = "abcde"
    journal_name = f"{identifier}.prepared"
    operations = (
        Operation(
            0,
            "delete",
            f"{old}/guide",
            was,
            delete_inode=(old_file.st_dev, old_file.st_ino),
        ),
        Operation(
            1,
            "rename-dir",
            new,
            source=old,
            directory_inode=(old_dir.st_dev, old_dir.st_ino),
        ),
        Operation(2, "write", f"{new}/guide", candidate=now),
        Operation(3, "write", backed, was, now),
    )
    with project_lock(tmp_path):
        metadata = require_project_lock(tmp_path).metadata
        previous_snapshot = capture_live_state(metadata, load_project_state(tmp_path))
        journal = Journal(
            identifier,
            operations,
            previous_snapshot,
            candidate_state(result, previous_snapshot, 0o755),
        )
        metadata.mkdir("transactions", 0o700)
        with metadata.child("transactions") as transactions:
            transactions.mkdir(journal_name, 0o700)
            with transactions.child(journal_name) as directory:
                write_journal(directory, journal)
        location_on_disk = tmp_path / ".scaf/transactions" / journal_name
        if location == "outside":
            assert (
                load_prepared_journal(location_on_disk, tmp_path).operations
                == operations
            )
        else:
            with pytest.raises(ScafTransactionError, match="Invalid prepared journal"):
                load_prepared_journal(location_on_disk, tmp_path)

    interrupted = snapshot(tmp_path)
    monkeypatch.chdir(tmp_path)
    if location == "outside":
        assert main(["status"]) == 0
        assert not location_on_disk.exists()
        assert snapshot(tmp_path) == before
    else:
        assert main(["status"]) == 2
        assert "Invalid prepared journal" in capsys.readouterr().err
        assert location_on_disk.is_dir()
        assert snapshot(tmp_path) == interrupted


@pytest.fixture
def updatable_project(tmp_path, isolate_git_config, monkeypatch):
    scratch = tmp_path / "temporary"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", None)
    parent = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template"},
        {"scaf.yaml": "{}\n", "template/file": "old"},
    )
    project = tmp_path / "my-project"
    assert main(["create", str(parent), str(project), "--defaults"]) == 0
    monkeypatch.chdir(project)
    yield parent, project
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("change", ["rename", "replace inode"])
def test_update_does_not_consume_changed_scratch_after_fsync(
    updatable_project, case_insensitive_scratch_lookup, monkeypatch, capsys, change
):
    parent, project = updatable_project
    commit_files(parent, {"template/file": "new"}, "Refresh file")
    touched = {}

    def change_scratch():
        (original,) = project.glob(".*.scaf-tmp")
        if change == "rename":
            touched[original.rename(original.with_name(original.name.upper()))] = b"new"
        else:
            touched[original.rename(original.with_name("moved"))] = b"new"
            original.write_bytes(b"not the scratch inode")
            touched[original] = b"not the scratch inode"

    failing = FailingFileOps(
        transaction_fs.file_ops, after=("fsync", "/file", change_scratch)
    )
    monkeypatch.setattr(transaction_fs, "file_ops", failing)
    capsys.readouterr()
    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert "ScafTransactionError:" in error and "scratch" in error
    assert (project / "file").read_bytes() == b"old"
    assert len(touched) == (1 if change == "rename" else 2)
    assert {path: path.read_bytes() for path in touched} == touched
    assert len(list((project / ".scaf/transactions").glob("*.prepared"))) == 1


def test_lock_and_recovery_errors_stop_update_before_reading_state(
    updatable_project, monkeypatch, capsys
):
    _, project = updatable_project
    (project / ".scaf/state.json").unlink()
    journal = project / ".scaf/transactions/0123456789abcdef.prepared"
    journal.mkdir(parents=True)
    before = snapshot(project)

    def forbid_clone(*args, **kwargs):
        pytest.fail("Update tried to clone before acquiring the lock and recovering")

    monkeypatch.setattr(GitClient, "clone", forbid_clone)

    with project_lock(project):
        assert main(["update"]) == 2
        assert "Another Scaf process" in capsys.readouterr().err
    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafTransactionError:") and journal.name in error
    assert journal.is_dir() and snapshot(project) == before


def test_prepared_recovery_restores_inputs_before_update_reads_them(
    tmp_path, isolate_git_config, monkeypatch, capsys
):
    project = tmp_path / "project"
    project.mkdir()
    previous, plan = fixture_project(project)
    lock_path = project / ".scaf/lock.yml"
    lock_path.chmod(0o640)
    with project_lock(project):
        transaction = prepare_transaction(project, plan, previous)
    (
        project / "old.txt"
    ).unlink()  # Crash after the prepared transaction deleted a file.
    lock_path.write_bytes(serialize_project_state(plan.result_state)["lock.yml"])
    monkeypatch.chdir(project)

    assert main(["update"]) == 2  # Recovered state points to a nonexistent repository.
    assert capsys.readouterr().err.startswith("ScafResolveError:")
    assert load_project_state(project) == previous
    assert (project / "old.txt").read_bytes() == b"delete me"
    assert not transaction.journal_root.exists()


@pytest.mark.parametrize("terminal", [False, True], ids=["rollback", "committed"])
def test_update_transaction_prepares_before_writes_and_honors_commit_marker(
    updatable_project, monkeypatch, capsys, terminal
):
    parent, project = updatable_project
    new = commit_files(parent, {"template/file": "new"}, "Refresh file")
    before = snapshot(project)
    journal_root = project / ".scaf/transactions"
    prepared = []

    def inspect_prepared():
        require_project_lock(project)
        assert snapshot(project) == before
        (journal,) = journal_root.glob("*.prepared")
        result = load_prepared_journal(journal, project).result.state
        assert result.lock["parent"]["commit"] == new
        assert result.manifest["parent"]["requested_ref"] == "main"
        assert (journal / "backups/0").read_bytes() == b"old"
        assert (journal / "candidates/0").read_bytes() == b"new"
        prepared.append(journal)
        if terminal:
            failing.after = ("rename", ".committed", fail_next_sync)

    def fail_next_sync():
        require_project_lock(project)
        failing.faults.append(("fsync", "/transactions"))

    failing = FailingFileOps(
        transaction_fs.file_ops,
        *([] if terminal else [("rename", ".committed")]),
        after=("rename", ".prepared", inspect_prepared),
    )
    monkeypatch.setattr(transaction_fs, "file_ops", failing)

    assert main(["update", "--vcs-ref", "main"]) == 2
    assert "ScafTransactionError:" in capsys.readouterr().err
    assert len(prepared) == 1 and not failing.faults
    if not terminal:
        assert snapshot(project) == before
        assert not list(journal_root.iterdir())
    else:
        assert (project / "file").read_text() == "new"
        assert load_project_state(project).manifest["parent"]["requested_ref"] == "main"
        assert list(journal_root.iterdir()) == [prepared[0].with_suffix(".committed")]
        assert main(["update"]) == 0
        assert not list(journal_root.iterdir())
        assert (project / "file").read_text() == "new"


def test_interrupted_update_reports_exit_130_and_recovers_on_status(
    updatable_project, monkeypatch, capsys
):
    parent, project = updatable_project
    commit_files(parent, {"template/file": "new"}, "Refresh file")
    before = snapshot(project)
    capsys.readouterr()

    def interrupt():
        raise KeyboardInterrupt

    failing = FailingFileOps(
        transaction_fs.file_ops, after=("replace", "/file", interrupt)
    )
    monkeypatch.setattr(transaction_fs, "file_ops", failing)

    assert main(["update"]) == 130
    assert capsys.readouterr().err == "scaf: interrupted\n"
    assert (project / "file").read_text() == "new"
    (journal,) = (project / ".scaf/transactions").glob("*.prepared")

    assert main(["status"]) == 0
    assert not journal.exists()
    assert snapshot(project) == before
