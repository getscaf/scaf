"""Prepare, apply, and roll back a recoverable Compose update."""

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import ScafTransactionError, ScafUpdateConflictError, ScafValidationError
from .journal import (
    Journal,
    Operation,
    journal_name,
    managed_path,
    read_journal,
    write_journal,
)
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
    remove_scratch,
    require_kind,
    scratch_name,
)
from .transaction_state import candidate_state, capture_live_state


@dataclass(frozen=True)
class PreparedTransaction:
    identifier: str
    project_root: Path
    journal_root: Path
    plan: ReconciliationPlan


def _operations(
    root: Directory, plan: ReconciliationPlan, previous: ProjectState
) -> tuple[Operation, ...]:
    managed = {entry.path: entry for entry in previous.files}
    missing = set()
    files = []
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
    journal = Journal(
        identifier,
        _operations(project.root, plan, previous_state),
        capture_live_state(project.metadata, previous_state),
        candidate_state(plan.result_state),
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
                if location / temporary in progress.changed:
                    try:
                        transactions.remove_tree(temporary)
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
    with _open_prepared(transaction) as (project, transactions, directory, journal):
        progress = Progress()
        terminal = f"{journal.identifier}.committed"
        try:
            for op in journal.operations:
                _validate_location(project, transactions, directory)
                _apply_operation(project.root, journal.identifier, op, progress)
            _validate_location(project, transactions, directory)
            journal.state_changes.apply(project.metadata, progress)
            _validate_location(project, transactions, directory)
            transactions.rename(directory, terminal)
        except ScafTransactionError as error:
            _failed_transaction(
                error, project, transactions, directory, journal, progress
            )
        # A successfully renamed marker is terminal even if this sync fails.
        transactions.sync()
        transactions.remove_tree(terminal)


def _apply_operation(
    root: Directory, identifier: str, op: Operation, progress: Progress
) -> None:
    with describe(f"{op.kind} managed path", root.path / op.path):
        with root.parent(op.path, check_case=op.backup is None) as (parent, name):
            if parent is None:
                raise ScafValidationError(
                    "Expected prepared parent directory is missing."
                )
            if op.kind == "mkdir":
                if parent.entry(name) is not None:
                    raise ScafValidationError("Directory target is no longer absent.")
                parent.mkdir(name, 0o777, progress)
            elif parent.snapshot(name) != op.backup:
                raise ScafValidationError(
                    "Current bytes or mode differ from the prepared backup or expected absence."
                )
            elif op.kind == "write":
                parent.write(
                    name,
                    op.candidate,
                    scratch=scratch_name(identifier, op.number),
                    progress=progress,
                )
            else:
                parent.unlink(name, progress)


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
    # Refuse unsafe ancestors before restoring anything, even if the normal
    # commit path never reached a particular operation.
    root = project.root
    for op in journal.operations:
        _validate_rollback_target(root, journal.identifier, op, progress)
    journal.state_changes.validate_targets(project.metadata, progress)
    for op in reversed(journal.operations):
        _validate_location(project, transactions, directory)
        _restore_operation(root, journal.identifier, op, progress)
    _validate_location(project, transactions, directory)
    journal.state_changes.restore(project.metadata, progress)
    _validate_location(project, transactions, directory)
    terminal = f"{journal.identifier}.aborted"
    transactions.rename(directory, terminal)
    transactions.sync()
    transactions.remove_tree(terminal)


def _validate_rollback_target(
    root: Directory, identifier: str, op: Operation, progress: Progress | None
) -> None:
    with describe("validate rollback path", root.path / op.path):
        with root.parent(op.path, check_case=op.backup is None) as (parent, name):
            if parent is not None:
                require_kind(parent, name, is_directory=op.kind == "mkdir")
                if op.kind != "mkdir":
                    scratch = scratch_name(identifier, op.number)
                    if progress is None or parent.path / scratch in progress.scratch:
                        require_kind(parent, scratch)
            elif op.backup is not None:
                raise ScafValidationError(
                    "Cannot restore backup: managed ancestor is missing."
                )


def _restore_operation(
    root: Directory, identifier: str, op: Operation, progress: Progress | None
) -> None:
    with describe("roll back managed path", root.path / op.path):
        with root.parent(op.path, check_case=op.backup is None) as (parent, name):
            if parent is None:
                if op.backup is not None:
                    raise ScafValidationError(
                        "Cannot restore backup: managed ancestor is missing."
                    )
                return
            entry = require_kind(parent, name, is_directory=op.kind == "mkdir")
            scratch = scratch_name(identifier, op.number)
            if op.kind != "mkdir":
                remove_scratch(parent, scratch, progress)
            if progress is not None and parent.path / name not in progress.changed:
                return
            if op.backup is not None:
                parent.write(name, op.backup, scratch=scratch)
            elif entry is None:
                parent.sync()
            elif op.kind == "mkdir":
                parent.rmdir(name, entry, retain_nonempty=True)
            else:
                parent.unlink(name)
