"""Prepare, apply, and roll back a recoverable Compose update."""

import secrets
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from stat import S_IXUSR

from .atomic_fs import creation_mode
from .errors import ScafTransactionError, ScafUpdateConflictError, ScafValidationError
from .journal import (
    Journal,
    Operation,
    journal_name,
    managed_path,
    read_journal,
    write_journal,
)
from .managed_paths import normalized_file_mode
from .project_lock import LockedProject, require_project_lock
from .reconciliation import (
    DeleteOperation,
    ReconciliationPlan,
    WriteOperation,
    matches_managed,
)
from .state_files import ProjectState
from .transaction_fs import (
    Directory,
    Progress,
    describe,
    open_project_root,
    require_kind,
)
from .transaction_operations import (
    apply_operation,
    check_restore_operation,
    restore_operation,
    verify_operation,
)
from .transaction_state import candidate_state, capture_live_state


@dataclass(frozen=True)
class PreparedTransaction:
    identifier: str
    project_root: Path
    journal_root: Path
    plan: ReconciliationPlan


def _replacement_mode(live: int, candidate: int) -> int:
    if not candidate & S_IXUSR:
        return live & ~0o111
    if not live & S_IXUSR:
        return live | ((live & 0o444) >> 2)
    return live


def _operations(
    root: Directory, plan: ReconciliationPlan, previous: ProjectState
) -> tuple[Operation, ...]:
    managed = {entry.path: entry for entry in previous.files}
    missing = set()
    files = []
    new_file_mask = None
    mutations = sorted(
        (
            op
            for op in plan.operations
            if isinstance(op, (WriteOperation, DeleteOperation))
        ),
        key=lambda op: op.path,
    )
    for op in mutations:
        try:
            path = managed_path(op.path)
            expected = managed.get(path)
            with root.parent(path, check_case=expected is None) as (parent, name):
                snapshot = None if parent is None else parent.snapshot(name)
            if expected is not None:
                if snapshot is None or not matches_managed(snapshot, expected):
                    raise ScafValidationError(
                        "Current bytes or mode differ from the previous managed state."
                    )
            elif snapshot is not None or isinstance(op, DeleteOperation):
                raise ScafValidationError("Expected a new, absent path.")
            if parent is None:
                parts = path.split("/")
                for length in range(1, len(parts)):
                    prefix = "/".join(parts[:length])
                    with root.parent(prefix, check_case=True) as (ancestor, basename):
                        if (
                            ancestor is None
                            or require_kind(ancestor, basename, is_directory=True)
                            is None
                        ):
                            missing.add(prefix)
            candidate = op.candidate if isinstance(op, WriteOperation) else None
            if candidate is not None:
                # Use the same live snapshot for the write mode and the backup.
                if snapshot is None:
                    if new_file_mask is None:
                        new_file_mask = creation_mode(0o7777)
                    mode = candidate.mode & new_file_mask
                else:
                    mode = _replacement_mode(snapshot.mode, candidate.mode)
                candidate = replace(candidate, mode=mode)
            files.append(
                (
                    path,
                    "write" if candidate is not None else "delete",
                    snapshot,
                    candidate,
                )
            )
        except (OSError, ScafValidationError, ValueError) as error:
            raise ScafUpdateConflictError(
                f"Cannot prepare update for {op.path!r}: {error}"
            ) from None
    directories = sorted(missing, key=lambda path: (path.count("/"), path))
    ops = [Operation(number, "mkdir", path) for number, path in enumerate(directories)]
    ops.extend(
        Operation(number, kind, path, backup, candidate)
        for number, (path, kind, backup, candidate) in enumerate(files, len(ops))
    )
    return tuple(ops)


def prepare_transaction(
    project_root: Path, plan: ReconciliationPlan, previous_state: ProjectState
) -> PreparedTransaction:
    """Verify the plan and durably publish its journal before any live writes."""
    project = require_project_lock(project_root)
    location = project.metadata.path / "transactions"
    identifier = secrets.token_hex(8)
    previous = capture_live_state(project.metadata, previous_state)
    operations = _operations(project.root, plan, previous_state)
    # The installed mode can lack owner execute if the live file lacks owner
    # read permission, or the creation umask masks it. Track the installed bit.
    written_modes = {
        op.path: normalized_file_mode(op.candidate.mode)
        for op in operations
        if op.candidate is not None
    }
    result = replace(
        plan.result_state,
        files=tuple(
            (
                replace(entry, mode=mode, executable=bool(mode & S_IXUSR))
                if (mode := written_modes.get(entry.path)) is not None
                and bool(mode & S_IXUSR) != entry.executable
                else entry
            )
            for entry in plan.result_state.files
        ),
    )
    plan = replace(plan, result_state=result)
    journal = Journal(
        identifier, operations, previous, candidate_state(result, previous)
    )
    temporary = f".{identifier}.tmp"
    prepared = f"{identifier}.prepared"
    progress = Progress()
    with describe("prepare transaction at", location):
        journal.validate_operations()
        if project.metadata.entry("transactions") is None:
            project.metadata.mkdir("transactions", 0o700)
        project.metadata.sync()
        with project.metadata.child("transactions") as transactions:
            if transactions.names():
                raise ScafTransactionError(
                    f"Recover existing transaction journals in {str(location)!r} first."
                )
            try:
                transactions.mkdir(temporary, 0o700, progress)
                with transactions.child(temporary) as directory:
                    write_journal(directory, journal)
                    _validate_location(project, transactions, directory)
                    transactions.rename(directory, prepared)
            except (OSError, ScafTransactionError, ScafValidationError) as error:
                if (expected := progress.created.get(location / temporary)) is not None:
                    try:
                        transactions.remove_tree(temporary, expected=expected)
                    except ScafTransactionError as cleanup:
                        raise ScafTransactionError(
                            f"Preparation failed: {error}; temporary journal cleanup failed: {cleanup}"
                        ) from None
                raise
            try:
                transactions.sync()
            except ScafTransactionError as error:
                # The name is already .prepared, but no managed changes began.
                with transactions.child(prepared) as directory:
                    _failed_transaction(
                        error, project, transactions, directory, journal, Progress()
                    )
    return PreparedTransaction(identifier, project.root.path, location / prepared, plan)


def _prepared_location(journal_root: Path, project_root: Path) -> tuple[Path, str]:
    location = journal_root.absolute()
    identifier, marker = journal_name(location.name)
    if (
        location.parent != project_root.absolute() / ".scaf" / "transactions"
        or marker != "prepared"
    ):
        raise ScafTransactionError(
            f"Expected a prepared journal in the project, found {str(location)!r}."
        )
    return location, identifier


def load_prepared_transaction(
    journal_root: Path, project_root: Path
) -> PreparedTransaction:
    """Load filesystem mutations and result state without needing an in-memory plan."""
    location, identifier = _prepared_location(journal_root, project_root)
    with (
        describe("load transaction", location),
        open_project_root(project_root) as root,
    ):
        with root.parent(".scaf/transactions/" + location.name) as (transactions, name):
            if transactions is None:
                raise ScafTransactionError(f"Missing journal {str(location)!r}.")
            with transactions.child(name) as directory:
                journal = read_journal(directory, identifier)
    operations = tuple(
        (
            WriteOperation(op.path, op.candidate)
            if op.kind == "write"
            else DeleteOperation(op.path)
        )
        for op in journal.operations
        if op.kind != "mkdir"
    )
    return PreparedTransaction(
        identifier,
        project_root.absolute(),
        location,
        ReconciliationPlan(operations, journal.result.state),
    )


@contextmanager
def _open_prepared(
    transaction: PreparedTransaction,
) -> Iterator[tuple[LockedProject, Directory, Directory, Journal]]:
    project = require_project_lock(transaction.project_root)
    location, identifier = _prepared_location(
        transaction.journal_root, transaction.project_root
    )
    if identifier != transaction.identifier:
        raise ScafTransactionError(
            f"Transaction ID does not match prepared journal {str(location)!r}."
        )
    with (
        describe("access prepared transaction", location),
        project.metadata.child("transactions") as transactions,
    ):
        with transactions.child(location.name) as directory:
            yield project, transactions, directory, read_journal(directory, identifier)


def _validate_location(
    project: LockedProject, transactions: Directory, directory: Directory
) -> None:
    project.validate()
    project.metadata.verify_child(transactions)
    transactions.verify_child(directory)


def commit_transaction(transaction: PreparedTransaction) -> None:
    with (
        _open_prepared(transaction) as (project, transactions, directory, journal),
        closing(Progress(lease_directories=True)) as progress,
    ):
        terminal = f"{journal.identifier}.committed"
        try:
            for op in journal.operations:
                _validate_location(project, transactions, directory)
                apply_operation(project.root, journal.identifier, op, progress)
            _validate_location(project, transactions, directory)
            state_changes = journal.state_changes
            state_changes.apply(project.metadata, progress)
            state_changes.verify_applied(project.metadata, progress)
            for op in journal.operations:
                verify_operation(project.root, op, progress)
            _validate_location(project, transactions, directory)
            transactions.rename(directory, terminal)
        except ScafTransactionError as error:
            _failed_transaction(
                error, project, transactions, directory, journal, progress
            )
        # A successfully renamed marker is terminal even if this sync fails.
        progress.close()
        transactions.sync()
        transactions.remove_tree(terminal)


def rollback_transaction(transaction: PreparedTransaction) -> None:
    with _open_prepared(transaction) as (project, transactions, directory, journal):
        _rollback(project, transactions, directory, journal, None)


def rollback_prepared(
    project: LockedProject, transactions: Directory, name: str, identifier: str
) -> None:
    """Recover exactly the on-disk journal validated under the caller's lock."""
    with (
        describe("roll back journal", transactions.path / name),
        transactions.child(name) as directory,
    ):
        _rollback(
            project, transactions, directory, read_journal(directory, identifier), None
        )


def _failed_transaction(
    error: ScafTransactionError,
    project: LockedProject,
    transactions: Directory,
    directory: Directory,
    journal: Journal,
    progress: Progress,
) -> None:
    try:
        _rollback(project, transactions, directory, journal, progress)
    except ScafTransactionError as rollback_error:
        raise ScafTransactionError(
            f"Transaction failed: {error}; rollback failed: {rollback_error}"
        ) from None
    raise error


def _rollback(
    project: LockedProject,
    transactions: Directory,
    directory: Directory,
    journal: Journal,
    progress: Progress | None,
) -> None:
    _validate_location(project, transactions, directory)
    # Refuse a managed file conflict before changing any path. Each operation
    # still rechecks its target immediately before restoring it.
    for op in journal.operations:
        check_restore_operation(project.root, op, progress)
    for op in reversed(journal.operations):
        _validate_location(project, transactions, directory)
        restore_operation(project.root, journal.identifier, op, progress)
    _validate_location(project, transactions, directory)
    journal.state_changes.restore(project.metadata, progress)
    _validate_location(project, transactions, directory)
    terminal = f"{journal.identifier}.aborted"
    transactions.rename(directory, terminal)
    if progress is not None:
        progress.close()
    transactions.sync()
    transactions.remove_tree(terminal)
