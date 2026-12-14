"""Plan updates without mutating the working tree.

Treat absence as a file value: a new, absent path is written; a local deletion
is kept if the template is unchanged and conflicts if it changed. If both the
user and the template deleted the file, only its managed-state entry is dropped.
"""

import hashlib
import stat
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path

from .errors import ScafUpdateConflictError, ScafValidationError
from .inventory import FileRecord
from .managed_paths import normalized_file_mode
from .paths import (
    case_alias_groups,
    normalize_relative_path,
    path_key,
    reserved_project_namespace,
)
from .state_files import ManagedFileState, ProjectState
from .transaction_fs import (
    Directory,
    FileSnapshot,
    NameCheck,
    PathInspection,
    PathSiblingError,
    PathSpellingError,
    open_project_root,
)


@dataclass(frozen=True)
class WriteOperation:
    path: str
    candidate: FileSnapshot


@dataclass(frozen=True)
class DeleteOperation:
    path: str


@dataclass(frozen=True)
class StateOnlyOperation:
    path: str
    candidate_state: ManagedFileState


@dataclass(frozen=True)
class KeepOperation:
    path: str
    result_state: ManagedFileState


ReconciliationOperation = (
    WriteOperation | DeleteOperation | StateOnlyOperation | KeepOperation
)


@dataclass(frozen=True)
class ReconciliationPlan:
    operations: tuple[ReconciliationOperation, ...]
    result_state: ProjectState


def _same_managed_file(left: FileSnapshot | None, right: FileSnapshot) -> bool:
    return (
        left is not None
        and left.content == right.content
        and normalized_file_mode(left.mode) == normalized_file_mode(right.mode)
    )


def matches_managed(snapshot: FileSnapshot, managed: ManagedFileState) -> bool:
    digest = hashlib.sha256(snapshot.content).hexdigest()
    return digest == managed.sha256 and normalized_file_mode(
        snapshot.mode
    ) == normalized_file_mode(managed.mode)


def read_snapshot(
    root: Path,
    path: str,
    *,
    inspection: PathInspection,
    name_check: NameCheck = "alias",
    root_fd: int | None = None,
) -> FileSnapshot | None:
    """Read a regular managed path, or return None for an absent one.

    Raise ScafValidationError or OSError on unsafe paths or failed reads. The
    descriptor walk avoids following retargeted project ancestors. All open
    entries are verified against their lstat results before use and the path is
    checked again before returning. This is not a lock for later operations.
    With a borrowed root_fd, the caller owns the descriptor and must verify
    that the named root still refers to it before using the result.
    Share the inspection's directory listings across reads.
    """
    path = normalize_relative_path(path, "managed path")
    if reserved_project_namespace(path):
        raise ScafValidationError("Path targets reserved project metadata.")
    root_context = (
        open_project_root(root, inspection=inspection)
        if root_fd is None
        else nullcontext(Directory(root_fd, root, inspection=inspection))
    )
    with root_context as directory:
        with directory.parent(path, name_check=name_check, check_leaf=False) as (
            parent,
            name,
        ):
            return (
                None if parent is None else parent.snapshot(name, name_check=name_check)
            )


def _mark_candidate_case_collisions(
    paths: Iterable[str], conflicts: dict[str, str]
) -> None:
    for spellings in case_alias_groups(paths):
        first, second, *_ = sorted(spellings)
        for name, affected in spellings.items():
            alias = second if name == first else first
            for path in affected:
                conflicts.setdefault(
                    path, f"Candidate case collision: {name!r} and {alias!r}."
                )


def _mark_transitions(
    previous: Mapping[str, ManagedFileState],
    incoming: Mapping[str, ManagedFileState],
    conflicts: dict[str, str],
) -> None:
    previous_folded = {path_key(path): path for path in previous}
    for new in incoming:
        old = previous_folded.get(path_key(new))
        if old is not None and old != new:
            reason = f"case-only rename from {old!r} to {new!r} is not supported; rename manually"
            conflicts.setdefault(old, reason)
            conflicts.setdefault(new, reason)

    for files, descendants in ((previous, incoming), (incoming, previous)):
        folded = {path_key(path): path for path in files}
        for path in sorted(descendants):
            parts = path_key(path).split("/")
            for length in range(1, len(parts)):
                parent = folded.get("/".join(parts[:length]))
                if parent is not None:
                    conflicts.setdefault(
                        parent, f"Managed file/directory transition with {path!r}."
                    )
                    conflicts.setdefault(
                        path, f"Managed file/directory transition with {parent!r}."
                    )


def _plan_path(
    path: str,
    previous: ManagedFileState | None,
    current: FileSnapshot | None,
    candidate: FileSnapshot | None,
    candidate_state: ManagedFileState | None,
    *,
    spelling_changed: bool,
) -> ReconciliationOperation | None:
    if previous is None:
        assert candidate is not None and candidate_state is not None
        if current is None:
            return WriteOperation(path, candidate)
        if _same_managed_file(current, candidate):
            return StateOnlyOperation(path, candidate_state)
        raise ScafValidationError("Would overwrite a different unmanaged file.")

    current_matches = current is not None and matches_managed(current, previous)
    if candidate is None:
        if current is None and not spelling_changed:
            return None
        if current_matches:
            return DeleteOperation(path)
        raise ScafValidationError("Changed locally, deleted in template.")

    assert candidate_state is not None
    if _same_managed_file(current, candidate):
        return StateOnlyOperation(path, candidate_state)
    if current_matches:
        return WriteOperation(path, candidate)
    if matches_managed(candidate, previous):
        retained = replace(
            candidate_state,
            sha256=previous.sha256,
            mode=previous.mode,
            executable=previous.executable,
            kind=previous.kind,
        )
        return KeepOperation(path, retained)
    if current is None and not spelling_changed:
        raise ScafValidationError("deleted locally, changed in template")
    raise ScafValidationError("Changed locally and in template.")


def plan_reconciliation(
    previous_state: ProjectState,
    current_root: Path,
    candidate_files: Mapping[str, FileRecord],
    candidate_state: ProjectState,
) -> ReconciliationPlan:
    """Compare the managed path union and return a deterministic, read-only plan."""
    previous = {}
    conflicts = {}
    for entry in previous_state.files:
        path = normalize_relative_path(entry.path, "managed path")
        namespace = reserved_project_namespace(path)
        if namespace == ".git":
            conflicts[entry.path] = (
                "previously managed path under .git is not supported"
            )
        elif namespace != ".scaf":
            previous[entry.path] = entry

    result_files = {entry.path: entry for entry in candidate_state.files}
    for path in result_files.keys() | candidate_files.keys():
        try:
            if reserved_project_namespace(
                normalize_relative_path(path, "managed path")
            ):
                raise ScafValidationError("Path targets reserved project metadata.")
        except ScafValidationError as error:
            conflicts.setdefault(path, str(error))
    _mark_candidate_case_collisions(result_files, conflicts)
    _mark_transitions(previous, result_files, conflicts)

    operations = []
    inspection = PathInspection()
    for path in sorted(previous.keys() | result_files.keys()):
        if path in conflicts:
            continue
        record = candidate_files.get(path)
        incoming = (
            FileSnapshot(record.content, stat.S_IMODE(record.mode)) if record else None
        )
        try:
            spelling_changed = False
            sibling = None
            try:
                try:
                    current = read_snapshot(current_root, path, inspection=inspection)
                except PathSiblingError as error:
                    if path not in previous:
                        raise
                    # Read only the exact entry to see whether we can leave it alone.
                    sibling = error
                    current = read_snapshot(
                        current_root, path, inspection=inspection, name_check="spelling"
                    )
            except PathSpellingError:
                if path not in previous:
                    raise
                # Treat a local spelling change as a modification, not as a
                # deletion or as a byte-for-byte match. Do not read the alias.
                current = None
                spelling_changed = True
            operation = _plan_path(
                path,
                previous.get(path),
                current,
                incoming,
                result_files.get(path),
                spelling_changed=spelling_changed,
            )
            if sibling is not None and not isinstance(
                operation, (KeepOperation, StateOnlyOperation)
            ):
                raise sibling
        except ScafValidationError as error:
            conflicts[path] = "\\n".join(str(error).splitlines())
        except OSError:
            conflicts[path] = (
                "Cannot safely read current path (unavailable or changed during inspection)."
            )
        else:
            if operation is not None:
                operations.append(operation)

    if conflicts:
        details = "\n".join(
            f"{path!r}: {conflicts[path]}" for path in sorted(conflicts)
        )
        raise ScafUpdateConflictError(f"Update conflicts:\n{details}")

    # Candidate state already includes state-only adoptions and omits deletions.
    for operation in operations:
        if isinstance(operation, KeepOperation):
            result_files[operation.path] = operation.result_state
    result_state = replace(
        candidate_state,
        files=tuple(result_files[path] for path in sorted(result_files)),
    )
    return ReconciliationPlan(tuple(operations), result_state)
