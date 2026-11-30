import json
import os
import select
import signal
import subprocess
import sys

import pytest
from support.transaction_projects import fixture_project, put, snapshot

from scaf_cli.errors import ScafTransactionError
from scaf_cli.project_lock import project_lock
from scaf_cli.recovery import recover_transactions
from scaf_cli.transactions import prepare_transaction, rollback_transaction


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
        put(tmp_path, "existing/update", b"replacement", 0o644)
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
        rollback_transaction(transaction)
        recover_transactions(tmp_path)
        recover_transactions(tmp_path)
    assert not (tmp_path / ".github/workflows").exists()
    assert (tmp_path / "existing").is_dir()
    assert snapshot(tmp_path) == {**original, ".github/notes": (b"unmanaged", 0o600)}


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


def test_restart_rollback_ignores_non_executable_permission_changes(tmp_path):
    previous, plan = fixture_project(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        # Match the candidate on one path and the backup on the other,
        # except for permissions that Git does not track.
        put(tmp_path, "existing/update", b"replacement", 0o664)
        old = tmp_path / "old.txt"
        old.chmod(0o644)
        inode = old.stat().st_ino
        recover_transactions(tmp_path)

    assert not transaction.journal_root.exists()
    restored = tmp_path / "existing/update"
    assert restored.read_bytes() == b"old bytes"
    assert restored.stat().st_mode & 0o777 == 0o751
    assert old.stat().st_ino == inode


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
    put(tmp_path, "existing/update", b"replacement", 0o644)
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


def test_recovery_restores_real_commit_killed_between_unlink_and_fsync(tmp_path):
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
from scaf_cli.transactions import commit_transaction, load_prepared_transaction
import os, signal, sys
class ExitAfterDelete(transaction_fs.FileOps):
    def unlink(self, name, *, dir_fd, path):
        super().unlink(name, dir_fd=dir_fd, path=path)
        if name == 'old.txt':
            os.kill(os.getpid(), signal.SIGKILL)
transaction_fs.file_ops = ExitAfterDelete()
root, journal = map(Path, sys.argv[1:])
with project_lock(root):
    commit_transaction(load_prepared_transaction(journal, root))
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
    assert (tmp_path / "existing/update").read_bytes() == b"replacement"
    with project_lock(tmp_path):
        recover_transactions(tmp_path)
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
