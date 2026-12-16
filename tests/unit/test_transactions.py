import json
import math
import os
import stat
from dataclasses import replace

import pytest
from support.failing_file_ops import FailingFileOps
from support.transaction_projects import (
    fixture_project,
    load_prepared_journal,
    load_project_state,
    managed,
    put,
    snapshot,
    state,
)

from scaf_cli import transaction_fs, transactions
from scaf_cli.errors import ScafTransactionError, ScafUpdateConflictError
from scaf_cli.project_lock import project_lock
from scaf_cli.reconciliation import (
    FileSnapshot,
    KeepOperation,
    ReconciliationPlan,
    StateOnlyOperation,
    WriteOperation,
)
from scaf_cli.recovery import recover_transactions
from scaf_cli.state_files import write_project_state
from scaf_cli.transactions import commit_transaction, prepare_transaction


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
        journal = load_prepared_journal(transaction.journal_root, tmp_path)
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
                "candidate_mode": 416,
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
    create, update, _ = plan.operations
    assert [op.candidate for op in journal.operations if op.kind == "write"] == [
        create.candidate,
        replace(update.candidate, mode=0o640),
    ]
    assert journal.result.state == plan.result_state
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
    assert stat.S_IMODE((tmp_path / "existing/update").stat().st_mode) == 0o640
    assert not (tmp_path / "old.txt").exists()
    assert load_project_state(tmp_path) == plan.result_state
    assert journals(tmp_path) == []


def test_commit_records_installed_executable_bit_for_new_file(tmp_path, monkeypatch):
    previous = state("old")
    write_project_state(tmp_path, previous)
    result = state("new", managed("script", b"new script", 0o755))
    plan = ReconciliationPlan(
        (WriteOperation("script", FileSnapshot(b"new script", 0o755)),), result
    )
    monkeypatch.setattr(
        transactions, "creation_mode", lambda mode: mode & ~stat.S_IXUSR
    )

    with project_lock(tmp_path):
        commit_transaction(prepare_transaction(tmp_path, plan, previous))

    assert not (tmp_path / "script").stat().st_mode & stat.S_IXUSR
    (entry,) = json.loads((tmp_path / ".scaf/state.json").read_bytes())["files"]
    assert entry["path"] == "script"
    assert entry["mode"] == 0o644
    assert entry["executable"] is False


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
        journal = load_prepared_journal(transaction.journal_root, tmp_path)
        assert journal.operations == ()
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


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", "old.txt"])
def test_mutated_target_alias_fails_verification_and_retains_journal(
    tmp_path, project, monkeypatch, path
):
    previous, plan = project
    target = tmp_path / path
    alias = target.with_name(target.name.upper())
    apply = transactions.apply_operation

    def apply_then_add_alias(root, identifier, op, progress):
        apply(root, identifier, op, progress)
        if op.path == path:
            if op.kind == "write":
                target.rename(alias)
            else:
                alias.write_bytes(b"local file")

    monkeypatch.setattr(transactions, "apply_operation", apply_then_add_alias)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        with pytest.raises(ScafTransactionError) as failure:
            commit_transaction(transaction)

    message = str(failure.value)
    assert "Cannot verify applied managed path" in message and alias.name in message
    assert "rollback failed: Cannot check rollback for managed path" in message
    assert alias.is_file()
    assert journals(tmp_path) == [f"{transaction.identifier}.prepared"]


def test_restore_rechecks_new_file_spelling_after_rollback_check(
    tmp_path, project, monkeypatch
):
    previous, plan = project
    path = ".github/workflows/ci.yml"
    target = tmp_path / path
    alias = target.with_name(target.name.upper())
    check = transactions.check_restore_operation

    def check_then_rename(root, op, progress, identifier):
        check(root, op, progress, identifier)
        if op.path == path:
            target.rename(alias)

    monkeypatch.setattr(transactions, "check_restore_operation", check_then_rename)
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        inject(monkeypatch, ("write", "/.scaf/state.json"))
        with pytest.raises(ScafTransactionError) as failure:
            commit_transaction(transaction)

    assert "rollback failed" in str(failure.value) and alias.name in str(failure.value)
    assert alias.read_bytes() == b"new bytes"
    assert journals(tmp_path) == [f"{transaction.identifier}.prepared"]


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


@pytest.mark.parametrize("path", ["existing/update", "old.txt"])
def test_live_rollback_does_not_reverse_unperformed_file_mutations(
    tmp_path, project, monkeypatch, path
):
    previous, plan = project
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        if path == "old.txt":
            (tmp_path / path).unlink()
        else:
            put(tmp_path, path, b"replacement", 0o644)
        # Stop after the abort marker so recovery can prove it's cleanup-only.
        inject(monkeypatch, ("rmdir", ".aborted"))
        with pytest.raises(ScafTransactionError, match=path):
            commit_transaction(transaction)
        assert journals(tmp_path) == [f"{transaction.identifier}.aborted"]
        recover_transactions(tmp_path)
    assert journals(tmp_path) == []
    assert not (tmp_path / ".github").exists()
    assert load_project_state(tmp_path) == previous
    if path == "old.txt":
        assert not (tmp_path / path).exists()
        assert (tmp_path / "existing/update").read_bytes() == b"old bytes"
    else:
        assert (tmp_path / path).read_bytes() == b"replacement"
        assert stat.S_IMODE((tmp_path / path).stat().st_mode) == 0o644


@pytest.mark.parametrize("timing", ["before commit", "during scratch fsync"])
def test_commit_recheck_preserves_external_replacement(
    tmp_path, project, monkeypatch, timing
):
    previous, plan = project
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)

        def edit():
            put(tmp_path, "existing/update", b"external replacement", 0o711)

        if timing == "before commit":
            edit()
        else:
            monkeypatch.setattr(
                transaction_fs,
                "file_ops",
                FailingFileOps(
                    transaction_fs.file_ops, after=("fsync", "/existing/update", edit)
                ),
            )
        with pytest.raises(ScafTransactionError, match="existing/update"):
            commit_transaction(transaction)
        assert (tmp_path / "existing/update").read_bytes() == b"external replacement"
        assert stat.S_IMODE((tmp_path / "existing/update").stat().st_mode) == 0o711
        assert not list((tmp_path / "existing").glob("*.scaf-tmp"))
    assert not (tmp_path / ".github").exists()
    assert journals(tmp_path) == []


@pytest.mark.parametrize("when", ["commit", "rollback"])
def test_retargeted_ancestor_is_not_followed(tmp_path, monkeypatch, when):
    root = tmp_path / "project"
    root.mkdir()
    previous, plan = fixture_project(root)
    outside = tmp_path / "out-of-tree"
    sentinel = put(outside, "update", b"sentinel", 0o600)

    def swap():
        (root / "existing").rename(tmp_path / "moved")
        (root / "existing").symlink_to(outside, target_is_directory=True)

    with project_lock(root):
        transaction = prepare_transaction(root, plan, previous)
        if when == "commit":
            swap()
        else:
            inject(monkeypatch, ("write", "/.scaf/state.json", swap))
        with pytest.raises(ScafTransactionError, match="existing"):
            commit_transaction(transaction)
        assert journals(root) == (
            [transaction.journal_root.name] if when == "rollback" else []
        )
        assert sentinel.read_bytes() == b"sentinel"
        assert stat.S_IMODE(sentinel.stat().st_mode) == 0o600


@pytest.mark.parametrize("timing", ["scratch", "before marker"])
def test_commit_rejects_detached_previously_checked_ancestor(
    tmp_path, monkeypatch, timing
):
    root = tmp_path / "project"
    root.mkdir()
    previous, plan = fixture_project(root)
    moved = tmp_path / "moved"
    sentinel = put(tmp_path / "outside", "update", b"outside sentinel", 0o600)

    def swap():
        (root / "existing").rename(moved)
        if timing == "before marker":
            # An intact real directory with identical bytes is not the one
            # whose entries we committed and fsynced.
            put(root, "existing/update", b"replacement", 0o640)
        else:
            (root / "existing").symlink_to(sentinel.parent, target_is_directory=True)

    with project_lock(root):
        transaction = prepare_transaction(root, plan, previous)
        path = "/existing/update" if timing == "scratch" else "/.scaf/state.json"
        monkeypatch.setattr(
            transaction_fs,
            "file_ops",
            FailingFileOps(transaction_fs.file_ops, after=("fsync", path, swap)),
        )
        with pytest.raises(ScafTransactionError, match="existing"):
            commit_transaction(transaction)
        assert journals(root) == [transaction.journal_root.name]
        assert sentinel.read_bytes() == b"outside sentinel"
        if timing == "scratch":
            assert (moved / "update").read_bytes() == b"old bytes"
            assert load_project_state(root) == previous
        else:
            assert (moved / "update").read_bytes() == b"replacement"
            assert (root / "existing/update").read_bytes() == b"replacement"


def test_live_rollback_leaves_unrelated_mkdir_target(tmp_path, project):
    previous, plan = project
    with project_lock(tmp_path):
        transaction = prepare_transaction(tmp_path, plan, previous)
        (tmp_path / ".github").mkdir()
        with pytest.raises(ScafTransactionError, match="Directory target"):
            commit_transaction(transaction)
    assert (tmp_path / ".github").is_dir()
    assert not (tmp_path / ".github/workflows").exists()
    assert journals(tmp_path) == []


def test_rejects_absent_previous_state(tmp_path):
    (tmp_path / ".scaf").mkdir()
    previous = state("old")
    plan = ReconciliationPlan((), state("new"))
    with project_lock(tmp_path), pytest.raises(ScafUpdateConflictError, match="state"):
        prepare_transaction(tmp_path, plan, previous)
    assert journals(tmp_path) == []


@pytest.mark.parametrize(
    "old_value,new_value", [(True, 1), (1, 1.0), ({True: [1]}, {1: [1]})]
)
def test_prepare_detects_type_only_changes_in_previous_answers(
    tmp_path, old_value, new_value
):
    previous = replace(state("old"), answers={"parent": {"value": old_value}})
    current = replace(previous, answers={"parent": {"value": new_value}})
    write_project_state(tmp_path, current)
    original = snapshot(tmp_path)
    with (
        project_lock(tmp_path),
        pytest.raises(ScafUpdateConflictError, match="changed since planning"),
    ):
        prepare_transaction(tmp_path, ReconciliationPlan((), state("new")), previous)
    assert snapshot(tmp_path) == original
    assert journals(tmp_path) == []


@pytest.mark.parametrize(
    ("answer", "changed_stamp"),
    [
        ("value: [{stamp}]\n", "2026-08-19T13:00:00+01:00"),
        ("value: {{{stamp}: example}}\n", "2026-08-19T13:00:00+01:00"),
        ("value: !!set {{{stamp}: null}}\n", "2026-08-19T13:00:00+01:00"),
        ("value: {stamp}\n", "2026-08-19T12:00:00"),
    ],
    ids=["offset-value", "offset-mapping-key", "offset-set-member", "naive-vs-aware"],
)
def test_prepare_rejects_changed_timestamp_offset(
    tmp_path, project, answer, changed_stamp
):
    _, plan = project
    answers = tmp_path / ".scaf/answers/parent.yml"
    answers.write_text(answer.format(stamp="2026-08-19T12:00:00Z"))
    with project_lock(tmp_path):
        previous = load_project_state(tmp_path)
        answers.write_text(answer.format(stamp=changed_stamp))
        edited = snapshot(tmp_path)
        with pytest.raises(ScafUpdateConflictError, match="changed since planning"):
            prepare_transaction(tmp_path, plan, previous)
        assert snapshot(tmp_path) == edited
        assert journals(tmp_path) == []


def test_prepare_checks_managed_state_field_types(tmp_path, project):
    previous, plan = project
    first, *remaining = previous.files
    previous = replace(previous, files=(replace(first, executable=1), *remaining))
    with (
        project_lock(tmp_path),
        pytest.raises(ScafUpdateConflictError, match="changed since planning"),
    ):
        prepare_transaction(tmp_path, plan, previous)
    assert journals(tmp_path) == []


def test_update_accepts_an_unchanged_stored_nan(tmp_path):
    previous = replace(state("old"), answers={"parent": {"value": float("nan")}})
    write_project_state(tmp_path, previous)
    result = replace(state("new"), answers=previous.answers)
    with project_lock(tmp_path):
        commit_transaction(
            prepare_transaction(tmp_path, ReconciliationPlan((), result), previous)
        )
    current = load_project_state(tmp_path)
    assert current.manifest == result.manifest
    assert math.isnan(current.answers["parent"]["value"])
    assert journals(tmp_path) == []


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


def with_child(base, child):
    return replace(
        base,
        manifest={
            **base.manifest,
            "dependencies": [{"name": child, "repo": "repo"}],
            "classifications": {child: {"excluded": [], "suppressed": []}},
        },
        lock={**base.lock, "children": {child: base.lock["parent"]}},
        answers={**base.answers, child: {"retained": child}},
    )


def test_dependency_rename_replaces_old_answer_file(tmp_path):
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


def model_case_insensitive_answers(monkeypatch, answers):
    """Resolve a variant spelling for lstat and replace while listing real names."""
    identity = answers.stat()
    real_lstat = os.lstat
    real_replace = transaction_fs.file_ops.replace

    def resolve(name, fd):
        if fd is not None and os.path.samestat(os.fstat(fd), identity):
            names = os.listdir(fd)
            if name not in names:
                return next(
                    (
                        actual
                        for actual in names
                        if actual.casefold() == name.casefold()
                    ),
                    name,
                )
        return name

    def lstat(name, *, dir_fd=None):
        return real_lstat(resolve(name, dir_fd), dir_fd=dir_fd)

    def replace_file(source, destination, *, dir_fd, path):
        real_replace(source, resolve(destination, dir_fd), dir_fd=dir_fd, path=path)

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(transaction_fs.file_ops, "replace", replace_file)


@pytest.mark.parametrize("timing", ["before recovery", "during scratch fsync"])
def test_recovery_preserves_unrecognized_case_variant_answer(
    tmp_path, monkeypatch, timing
):
    previous = with_child(state("old"), "child")
    result = with_child(state("new"), "Child")
    write_project_state(tmp_path, previous)
    answers = tmp_path / ".scaf/answers"
    original = (answers / "child.yml").read_bytes()
    with project_lock(tmp_path):
        transaction = prepare_transaction(
            tmp_path, ReconciliationPlan((), result), previous
        )
    (answers / "child.yml").unlink()

    def add_alias():
        put(answers, "CHILD.yml", b"retained: local\n", 0o640)

    if timing == "before recovery":
        add_alias()
    model_case_insensitive_answers(monkeypatch, answers)
    if timing == "during scratch fsync":
        monkeypatch.setattr(
            transaction_fs,
            "file_ops",
            FailingFileOps(
                transaction_fs.file_ops,
                after=("fsync", "/answers/child.yml", add_alias),
            ),
        )
    with (
        project_lock(tmp_path),
        pytest.raises(ScafTransactionError, match=r"CHILD\.yml"),
    ):
        recover_transactions(tmp_path)
    target = answers / "CHILD.yml"
    assert target.read_bytes() == b"retained: local\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert transaction.journal_root.is_dir()
    # Once the conflicting entry is removed, recovery can complete, including
    # scratch cleanup when the alias appeared during the attempted restore.
    target.unlink()
    with project_lock(tmp_path):
        recover_transactions(tmp_path)
    assert (answers / "child.yml").read_bytes() == original
    assert sorted(path.name for path in answers.iterdir()) == [
        "child.yml",
        "parent.yml",
    ]
    assert journals(tmp_path) == []


@pytest.mark.parametrize("applied", [False, True])
def test_recovery_accepts_the_journaled_case_variant_answer(
    tmp_path, monkeypatch, applied
):
    previous = with_child(state("old"), "child")
    result = with_child(state("new"), "Child")
    write_project_state(tmp_path, previous)
    answers = tmp_path / ".scaf/answers"
    original = snapshot(tmp_path)
    with project_lock(tmp_path):
        transaction = prepare_transaction(
            tmp_path, ReconciliationPlan((), result), previous
        )
    if applied:
        (answers / "child.yml").unlink()
        candidate = transaction.journal_root / "result-state/answers/Child.yml"
        put(
            answers,
            "Child.yml",
            candidate.read_bytes(),
            stat.S_IMODE(candidate.stat().st_mode),
        )
    model_case_insensitive_answers(monkeypatch, answers)
    with project_lock(tmp_path):
        recover_transactions(tmp_path)
    assert snapshot(tmp_path) == original
    assert journals(tmp_path) == []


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
