import json
import stat
from dataclasses import replace

import pytest
from support.failing_file_ops import FailingFileOps
from support.transaction_projects import fixture_project, managed, put, snapshot, state

from scaf_cli import transaction_fs
from scaf_cli.errors import ScafTransactionError, ScafUpdateConflictError
from scaf_cli.project_lock import project_lock
from scaf_cli.reconciliation import (
    KeepOperation,
    ReconciliationPlan,
    StateOnlyOperation,
)
from scaf_cli.recovery import recover_transactions
from scaf_cli.state_files import load_project_state, write_project_state
from scaf_cli.transactions import (
    commit_transaction,
    load_prepared_transaction,
    prepare_transaction,
)


@pytest.fixture
def project(tmp_path):
    return fixture_project(tmp_path)


def inject(monkeypatch, *faults):
    failing = FailingFileOps(transaction_fs.file_ops, *faults)
    monkeypatch.setattr(transaction_fs, "file_ops", failing)
    return failing


def journals(root):
    directory = root / ".scaf/transactions"
    return (
        sorted(entry.name for entry in directory.iterdir())
        if directory.exists()
        else []
    )


def test_prepare_journals_verified_bytes_modes_and_order(
    tmp_path, project, monkeypatch
):
    previous, plan = project
    original = snapshot(tmp_path)
    trace = inject(monkeypatch)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        loaded = load_prepared_transaction(transaction.journal_root, tmp_path)
    identifier = transaction.identifier
    root = transaction.journal_root
    assert journals(tmp_path) == [f"{identifier}.prepared"]
    assert json.loads((root / "operations.json").read_bytes()) == {
        "schema_version": 1,
        "transaction_id": identifier,
        "operations": [
            {"id": 0, "kind": "mkdir", "path": ".github", "existed": False},
            {"id": 1, "kind": "mkdir", "path": ".github/workflows", "existed": False},
            {
                "id": 2,
                "kind": "write",
                "path": ".github/workflows/ci.yml",
                "candidate": "candidates/2",
                "candidate_mode": 420,
                "existed": False,
            },
            {
                "id": 3,
                "kind": "write",
                "path": "existing/update",
                "candidate": "candidates/3",
                "candidate_mode": 420,
                "existed": True,
                "backup": "backups/3",
                "backup_mode": 489,
            },
            {
                "id": 4,
                "kind": "delete",
                "path": "old.txt",
                "backup": "backups/4",
                "backup_mode": 416,
                "existed": True,
            },
        ],
        "created_entries": [
            {"path": ".github", "kind": "directory"},
            {"path": ".github/workflows", "kind": "directory"},
            {"path": ".github/workflows/ci.yml", "kind": "file"},
        ],
        "metadata": {"previous": "previous-state", "result": "result-state"},
    }
    assert (root / "backups/3").read_bytes() == b"old bytes"
    assert (root / "backups/4").read_bytes() == b"delete me"
    assert (root / "candidates/2").read_bytes() == b"new bytes"
    assert (
        root / "previous-state/answers/parent.yml"
    ).read_bytes() == b"# original byte representation\nvalue: private-old\n"
    assert (
        root / "result-state/answers/parent.yml"
    ).read_bytes() == b"value: private-new\n"
    assert loaded.plan == plan
    assert [path for action, path in trace.calls if action == "rename"] == [str(root)]
    for name in (
        "operations.json",
        "backups/3",
        "candidates/2",
        "previous-state/state.json",
        "result-state/lock.yml",
    ):
        assert (
            "fsync",
            str(root.with_name(f".{identifier}.tmp") / name),
        ) in trace.calls
    assert trace.calls.index(("rename", str(root))) < trace.calls.index(
        ("fsync", str(root.parent)), trace.calls.index(("rename", str(root)))
    )
    assert snapshot(tmp_path) == original


def test_commit_changes_managed_files_and_state_preserving_lock(tmp_path, project):
    previous, plan = project
    with project_lock(tmp_path):
        lock = tmp_path / ".scaf/scaf.lock"
        inode = lock.stat().st_ino
        commit_transaction(prepare_transaction(tmp_path, plan, previous))
        assert lock.stat().st_ino == inode
    assert (tmp_path / ".github/workflows/ci.yml").read_bytes() == b"new bytes"
    assert (tmp_path / "existing/update").read_bytes() == b"replacement"
    assert stat.S_IMODE((tmp_path / "existing/update").stat().st_mode) == 0o644
    assert not (tmp_path / "old.txt").exists()
    assert load_project_state(tmp_path) == plan.result_state
    assert journals(tmp_path) == []


def test_noop_file_decisions_are_only_persisted_in_result_state(tmp_path, project):
    previous, plan = project
    modified = put(tmp_path, "existing/update", b"local-only", 0o700)
    adopted = put(tmp_path, "unmanaged", b"adopted", 0o640)
    inode = adopted.stat().st_ino
    adopted_state = managed("unmanaged", b"adopted", 0o640)
    result = replace(plan.result_state, files=(*previous.files, adopted_state))
    plan = ReconciliationPlan(
        (
            KeepOperation("existing/update", previous.files[0]),
            StateOnlyOperation("unmanaged", adopted_state),
        ),
        result,
    )
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        loaded = load_prepared_transaction(transaction.journal_root, tmp_path)
        assert loaded.plan.operations == ()
        commit_transaction(transaction)
    assert modified.read_bytes() == b"local-only"
    assert adopted.read_bytes() == b"adopted" and adopted.stat().st_ino == inode
    assert load_project_state(tmp_path) == result


@pytest.mark.parametrize(
    "path,content,mode",
    [
        (".github/workflows/ci.yml", b"new bytes", 0o644),
        ("existing/update", b"user edit", 0o751),
        ("existing/update", b"old bytes", 0o644),
        ("old.txt", b"local delete conflict", 0o640),
    ],
)
def test_prepare_rejects_changes_since_planning(tmp_path, project, path, content, mode):
    previous, plan = project
    put(tmp_path, path, content, mode)
    original = snapshot(tmp_path)
    with project_lock(tmp_path), pytest.raises(ScafUpdateConflictError, match=path):
        prepare_transaction(tmp_path, plan, previous)
    assert snapshot(tmp_path) == original
    assert journals(tmp_path) == []


def test_prepare_rejects_stale_state(tmp_path, project):
    previous, plan = project
    original = snapshot(tmp_path)
    with project_lock(tmp_path), pytest.raises(ScafUpdateConflictError):
        prepare_transaction(
            tmp_path,
            plan,
            replace(previous, answers={"parent": {"value": "private-stale"}}),
        )
    assert snapshot(tmp_path) == original
    assert journals(tmp_path) == []


@pytest.mark.parametrize(
    "action,suffix",
    [
        ("write", "/operations.json"),
        ("rename", ".prepared"),
        ("fsync", "/candidates/2"),
    ],
)
def test_prepare_failure_removes_temp_without_mutation(
    tmp_path, project, monkeypatch, action, suffix
):
    previous, plan = project
    original = snapshot(tmp_path)
    with project_lock(tmp_path):
        failing = inject(monkeypatch, (action, suffix))
        with pytest.raises(ScafTransactionError, match="injected"):
            prepare_transaction(tmp_path, plan, previous)
    assert snapshot(tmp_path) == original
    assert journals(tmp_path) == []
    assert not failing.faults


def test_failed_prepared_marker_sync_leaves_project_untouched(
    tmp_path, project, monkeypatch
):
    previous, plan = project
    original = snapshot(tmp_path)
    with project_lock(tmp_path):
        (tmp_path / ".scaf/transactions").mkdir()
        failing = inject(monkeypatch, ("fsync", "/transactions", 2))
        with pytest.raises(ScafTransactionError, match="injected"):
            prepare_transaction(tmp_path, plan, previous)
    assert snapshot(tmp_path) == original
    assert journals(tmp_path) == []
    assert any(
        action == "rename" and path.endswith(".prepared")
        for action, path in failing.calls
    )


@pytest.mark.parametrize(
    "action,suffix,occurrence",
    [
        ("mkdir", "/.github/workflows", 1),
        ("write", "/existing/update", 1),
        ("replace", "/existing/update", 1),
        ("unlink", "/old.txt", 1),
        ("chmod", "/existing/update", 1),
        ("write", "/.scaf/state.json", 1),
        ("fsync", "/existing/update", 1),
        ("fsync", "/.github", 2),
        ("fsync", "/.github/workflows", 2),
        ("fsync", "/existing", 1),
        ("fsync", "project-root", 2),
        ("rename", ".committed", 1),
    ],
)
def test_commit_failure_restores_bytes_modes_state_and_lock(
    tmp_path, project, monkeypatch, action, suffix, occurrence
):
    previous, plan = project
    original = snapshot(tmp_path)
    if suffix == "project-root":
        suffix = str(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        lock = tmp_path / ".scaf/scaf.lock"
        inode = lock.stat().st_ino
        failing = inject(monkeypatch, (action, suffix, occurrence))
        with pytest.raises(ScafTransactionError, match="injected"):
            commit_transaction(transaction)
        assert lock.stat().st_ino == inode
    assert not failing.faults
    assert snapshot(tmp_path) == original
    assert (tmp_path / "existing").is_dir()
    assert not (tmp_path / ".github").exists()
    assert journals(tmp_path) == []


def test_rollback_failure_reports_both_errors_and_retains_journal(
    tmp_path, project, monkeypatch
):
    previous, plan = project
    original = snapshot(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        inject(
            monkeypatch, ("write", "/.scaf/state.json"), ("replace", "/existing/update")
        )
        with pytest.raises(ScafTransactionError) as failure:
            commit_transaction(transaction)
        message = str(failure.value)
        assert "injected write: /.scaf/state.json" in message
        assert "injected replace: /existing/update" in message
        assert "private-old" not in message and "replacement" not in message
        assert journals(tmp_path) == [transaction.journal_root.name]
        recover_transactions(tmp_path)
    assert snapshot(tmp_path) == original
    assert journals(tmp_path) == []


@pytest.mark.parametrize("outcome", ["committed", "aborted"])
def test_terminal_parent_sync_failure_never_reverts_suffix(
    tmp_path, project, monkeypatch, outcome
):
    previous, plan = project
    original = snapshot(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        faults = [("fsync", "/transactions")]
        if outcome == "aborted":
            faults.insert(0, ("write", "/.scaf/state.json"))
        inject(monkeypatch, *faults)
        with pytest.raises(ScafTransactionError, match="injected fsync"):
            commit_transaction(transaction)
        assert journals(tmp_path) == [f"{transaction.identifier}.{outcome}"]
        terminal_state = snapshot(tmp_path)
        recover_transactions(tmp_path)
        assert snapshot(tmp_path) == terminal_state
    assert (terminal_state == original) == (outcome == "aborted")
    assert journals(tmp_path) == []


@pytest.mark.parametrize("action", ["rmdir", "fsync"])
def test_terminal_cleanup_failure_does_not_roll_back(
    tmp_path, project, monkeypatch, action
):
    previous, plan = project
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        if action == "rmdir":
            inject(monkeypatch, ("rmdir", ".committed"))
        else:
            inject(monkeypatch, ("fsync", "/transactions", 2))
        with pytest.raises(ScafTransactionError, match="injected"):
            commit_transaction(transaction)
        assert journals(tmp_path) == (
            [f"{transaction.identifier}.committed"] if action == "rmdir" else []
        )
        recover_transactions(tmp_path)
    assert load_project_state(tmp_path) == plan.result_state
    assert journals(tmp_path) == []


def test_commit_recheck_preserves_external_replacement(tmp_path, project):
    previous, plan = project
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        put(tmp_path, "existing/update", b"external replacement", 0o711)
        expected = snapshot(tmp_path)
        with pytest.raises(ScafTransactionError, match="existing/update"):
            commit_transaction(transaction)
        assert snapshot(tmp_path) == expected
    assert not (tmp_path / ".github").exists()
    assert journals(tmp_path) == []


@pytest.mark.parametrize("when", ["commit", "rollback"])
def test_retargeted_ancestor_is_not_followed(tmp_path, project, monkeypatch, when):
    previous, plan = project
    outside = tmp_path / "out-of-tree"
    sentinel = put(outside, "update", b"sentinel", 0o600)

    def swap():
        (tmp_path / "existing").rename(tmp_path / "moved")
        (tmp_path / "existing").symlink_to(outside, target_is_directory=True)

    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        if when == "commit":
            swap()
        else:
            inject(monkeypatch, ("write", "/.scaf/state.json", swap))
        with pytest.raises(ScafTransactionError, match="existing"):
            commit_transaction(transaction)
        assert journals(tmp_path) == [transaction.journal_root.name]
        assert sentinel.read_bytes() == b"sentinel"
        assert stat.S_IMODE(sentinel.stat().st_mode) == 0o600


def test_records_absent_previous_state_and_restores_absence(tmp_path, monkeypatch):
    (tmp_path / ".scaf").mkdir()
    previous = state("old")
    plan = ReconciliationPlan((), state("new"))
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        assert (
            json.loads((transaction.journal_root / "operations.json").read_bytes())[
                "metadata"
            ]["previous_state_absent"]
            is True
        )
        inject(monkeypatch, ("write", "/.scaf/state.json"))
        with pytest.raises(ScafTransactionError, match="injected"):
            commit_transaction(transaction)
        assert {entry.name for entry in (tmp_path / ".scaf").iterdir()} == {
            "transactions",
            "scaf.lock",
        }
        commit_transaction(prepare_transaction(tmp_path, plan, previous))
    assert load_project_state(tmp_path) == plan.result_state


def test_prepare_does_not_treat_answer_files_without_core_state_as_absent(
    tmp_path, project
):
    previous, plan = project
    for name in ("manifest.yml", "lock.yml", "state.json"):
        (tmp_path / ".scaf" / name).unlink()
    original = snapshot(tmp_path)
    with project_lock(tmp_path), pytest.raises(ScafUpdateConflictError):
        prepare_transaction(tmp_path, plan, previous)
    assert snapshot(tmp_path) == original
    assert journals(tmp_path) == []


def test_dependency_rename_replaces_old_answer_file(tmp_path):
    def with_child(base, child):
        return replace(
            base,
            manifest={
                **base.manifest,
                "dependencies": [{"name": child, "repo": "repo"}],
            },
            lock={**base.lock, "children": {child: base.lock["parent"]}},
            answers={**base.answers, child: {"retained": child}},
        )

    previous = with_child(state("old"), "zchild")
    result = with_child(state("new"), "Zchild")
    write_project_state(tmp_path, previous)
    put(tmp_path, ".scaf/answers/unmanaged.txt", b"local", 0o600)
    with project_lock(tmp_path):
        plan = ReconciliationPlan((), result)
        commit_transaction(prepare_transaction(tmp_path, plan, previous))
    assert load_project_state(tmp_path) == result
    assert sorted(entry.name for entry in (tmp_path / ".scaf/answers").iterdir()) == [
        "Zchild.yml",
        "parent.yml",
        "unmanaged.txt",
    ]


def test_retargeted_transactions_directory_cannot_be_committed(
    tmp_path, project, monkeypatch
):
    previous, plan = project
    location = tmp_path / ".scaf/transactions"
    displaced = tmp_path / "displaced"
    original = snapshot(tmp_path)

    def swap():
        location.rename(displaced)
        location.symlink_to(displaced, target_is_directory=True)

    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        # Fail a file write after redirecting the journal parent; it must not
        # let rollback rename the journal through the stale transactions fd.
        inject(monkeypatch, ("write", "/existing/update", swap))
        with pytest.raises(ScafTransactionError, match="transactions"):
            commit_transaction(transaction)
        assert (displaced / transaction.journal_root.name).is_dir()
        location.unlink()
        displaced.rename(location)
        recover_transactions(tmp_path)
    assert snapshot(tmp_path) == original
