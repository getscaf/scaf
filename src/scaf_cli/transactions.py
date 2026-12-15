"""Prepare, apply, and roll back a recoverable Compose update."""

import os
import secrets
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from stat import S_IXUSR
from subprocess import CalledProcessError

from .atomic_fs import creation_mode
from .errors import ScafTransactionError, ScafUpdateConflictError, ScafValidationError
from .journal import (
    Journal,
    Operation,
    journal_name,
    managed_path,
    order_operations,
    read_journal,
    write_journal,
)
from .managed_paths import normalized_file_mode
from .paths import path_key, path_prefixes, same_spelling, spelling_pairs
from .project_lock import LockedProject, require_project_lock
from .reconciliation import (
    DeleteOperation,
    ReconciliationPlan,
    WriteOperation,
    directory_spelling_pairs,
    matches_managed,
    transition_alternates,
)
from .state_files import ProjectState
from .transaction_fs import (
    Directory,
    Progress,
    describe,
    require_kind,
    require_single_link,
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


def _replacement_mode(live: int, candidate: int) -> int:
    if not candidate & S_IXUSR:
        return live & ~0o111
    if not live & S_IXUSR:
        return live | ((live & 0o444) >> 2)
    return live


def _operations(
    root: Directory,
    plan: ReconciliationPlan,
    previous: ProjectState,
    allowed_mode: int,
) -> tuple[Operation, ...]:
    managed = {entry.path: entry for entry in previous.files}
    result = {entry.path for entry in plan.result_state.files}
    pairs = spelling_pairs(managed, result)
    old_by_new = {new: old for old, new in pairs.items()}
    directory_pairs = directory_spelling_pairs(managed, result)
    probe = replace(
        root, alternates=transition_alternates(root.path, {**directory_pairs, **pairs})
    )
    missing = set()
    operations = []
    mutations = sorted(
        (
            op
            for op in plan.operations
            if isinstance(op, (WriteOperation, DeleteOperation))
        ),
        key=lambda op: op.path,
    )
    deleted = {op.path for op in mutations if isinstance(op, DeleteOperation)}
    written = {op.path for op in mutations if isinstance(op, WriteOperation)}
    written_directories = {prefix for path in written for prefix in path_prefixes(path)}
    old_directories = {
        path_key(prefix): prefix for path in managed for prefix in path_prefixes(path)
    }
    old_deletes = {path_key(path): path for path in deleted}
    existing_targets = set()
    for old, new in sorted(directory_pairs.items()):
        if new not in written_directories:
            continue
        try:
            with probe.parent(old, name_check="transition") as (parent, name):
                if parent is None or not parent.check_name(name, "transition"):
                    continue
                with parent.child(name) as directory:
                    existing_targets.add(new)
                    if not same_spelling(Path(old).name, Path(new).name):
                        _check_directory_shell(
                            directory, old, old_directories, old_deletes
                        )
                        operations.append(
                            Operation(
                                0,
                                "rename-dir",
                                new,
                                source=old,
                                directory_inode=directory.inode(),
                            )
                        )
        except (OSError, ScafValidationError, ScafTransactionError) as error:
            raise ScafUpdateConflictError(
                f"Cannot prepare update for {old!r}: {error}"
            ) from None
    renamed_directories = {op.source for op in operations}
    for op in mutations:
        try:
            path = managed_path(op.path)
            expected = managed.get(path)
            if expected is None and (old := old_by_new.get(path)) not in deleted:
                expected = managed.get(old)
            delete_inode = None
            verify_inode = isinstance(op, DeleteOperation) and (
                pairs.get(path) in written
                or renamed_directories.intersection(path_prefixes(path))
            )
            single_link = verify_inode or (
                isinstance(op, WriteOperation)
                and expected is not None
                and probe.has_case_transition(path)
            )
            with probe.parent(path, name_check="transition", check_leaf=False) as (
                parent,
                name,
            ):
                entry = (
                    parent.entry(name) if single_link and parent is not None else None
                )
                snapshot = (
                    None
                    if parent is None
                    else parent.snapshot(name, name_check="transition")
                )
                if entry is not None:
                    after = parent.entry(name)
                    if after is None or not os.path.samestat(entry, after):
                        raise ScafValidationError(
                            "File identity changed during preparation."
                        )
                    require_single_link(after)
                    if verify_inode:
                        delete_inode = entry.st_dev, entry.st_ino
            if expected is not None:
                if snapshot is None or not matches_managed(snapshot, expected):
                    raise ScafValidationError(
                        "Current bytes or mode differ from the previous managed state."
                    )
            elif snapshot is not None or isinstance(op, DeleteOperation):
                raise ScafValidationError("Expected a new, absent path.")
            if parent is None:
                for prefix in path_prefixes(path):
                    if prefix in existing_targets:
                        continue
                    with probe.parent(prefix, name_check="transition") as (
                        ancestor,
                        basename,
                    ):
                        if (
                            ancestor is None
                            or not ancestor.check_name(basename, "transition")
                            or require_kind(ancestor, basename, is_directory=True)
                            is None
                        ):
                            missing.add(prefix)
            candidate = op.candidate if isinstance(op, WriteOperation) else None
            operations.append(
                Operation(
                    0,
                    "write" if candidate is not None else "delete",
                    path,
                    snapshot,
                    candidate,
                    delete_inode=delete_inode,
                )
            )
        except (OSError, ScafValidationError, ValueError) as error:
            raise ScafUpdateConflictError(
                f"Cannot prepare update for {op.path!r}: {error}"
            ) from None
    # The new spelling can sort before its corresponding delete. Use the
    # journal snapshots only after preparation has captured them all.
    deleted_snapshots = {op.path: op.backup for op in operations if op.kind == "delete"}
    for index, op in enumerate(operations):
        if op.candidate is None:
            continue
        live = op.backup or deleted_snapshots.get(old_by_new.get(op.path))
        mode = (
            op.candidate.mode & allowed_mode
            if live is None
            else _replacement_mode(live.mode, op.candidate.mode)
        )
        operations[index] = replace(op, candidate=replace(op.candidate, mode=mode))
    operations.extend(Operation(0, "mkdir", path) for path in missing)
    return tuple(
        replace(op, number=number)
        for number, op in enumerate(order_operations(tuple(operations)))
    )


def _check_directory_shell(
    directory: Directory,
    path: str,
    directories: dict[str, str],
    deletes: dict[str, str],
) -> None:
    """Only known directory entries and files scheduled to be deleted may move."""
    for listed in directory.names():
        key = path_key(f"{path}/{listed}")
        expected = directories.get(key) or deletes.get(key)
        if expected is None or not directory.check_name(Path(expected).name, "alias"):
            raise ScafValidationError(
                f"Unmanaged entry {listed!r} in renamed directory."
            )
        name = Path(expected).name
        if key in directories:
            with directory.child(name) as child:
                _check_directory_shell(child, expected, directories, deletes)
        else:
            require_kind(directory, name)


def prepare_transaction(
    project_root: Path, plan: ReconciliationPlan, previous_state: ProjectState
) -> PreparedTransaction:
    """Verify the plan and durably publish its journal before any live writes."""
    project = require_project_lock(project_root)
    try:
        allowed_mode = creation_mode(0o7777)
    except (OSError, CalledProcessError, ValueError):
        raise ScafTransactionError("Cannot read umask to prepare update.") from None
    location = project.metadata.path / "transactions"
    identifier = secrets.token_hex(8)
    previous = capture_live_state(project.metadata, previous_state)
    operations = _operations(project.root, plan, previous_state, allowed_mode)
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
    journal = Journal(
        identifier,
        operations,
        previous,
        candidate_state(result, previous, allowed_mode),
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
    return PreparedTransaction(identifier, project.root.path, location / prepared)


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


def _transaction_root(root: Directory, journal: Journal) -> Directory:
    previous = {entry.path for entry in journal.previous.state.files}
    result = {entry.path for entry in journal.result.state.files}
    pairs = {
        **directory_spelling_pairs(previous, result),
        **spelling_pairs(previous, result),
    }
    return (
        replace(root, alternates=transition_alternates(root.path, pairs))
        if pairs
        else root
    )


def commit_transaction(transaction: PreparedTransaction) -> None:
    with (
        _open_prepared(transaction) as (project, transactions, directory, journal),
        closing(Progress(lease_directories=True)) as progress,
    ):
        terminal = f"{journal.identifier}.committed"
        root = _transaction_root(project.root, journal)
        try:
            for op in journal.operations:
                _validate_location(project, transactions, directory)
                apply_operation(root, journal.identifier, op, progress)
            _validate_location(project, transactions, directory)
            state_changes = journal.state_changes
            state_changes.apply(project.metadata, progress)
            state_changes.verify_applied(project.metadata, progress)
            for op in journal.operations:
                verify_operation(root, op, progress)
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
    root = _transaction_root(project.root, journal)
    # Refuse a managed file conflict before changing any path. Each operation
    # still rechecks its target immediately before restoring it.
    for op in journal.operations:
        check_restore_operation(root, op, progress, journal.identifier)
    for op in reversed(journal.operations):
        _validate_location(project, transactions, directory)
        restore_operation(root, journal.identifier, op, progress)
    _validate_location(project, transactions, directory)
    journal.state_changes.restore(project.metadata, progress)
    _validate_location(project, transactions, directory)
    terminal = f"{journal.identifier}.aborted"
    transactions.rename(directory, terminal)
    if progress is not None:
        progress.close()
    transactions.sync()
    transactions.remove_tree(terminal)
