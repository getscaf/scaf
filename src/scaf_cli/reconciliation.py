"""Plan updates without mutating the working tree.

Treat absence as a file value: a new, absent path is written; a local deletion
is kept if the template is unchanged and conflicts if it changed. If both the
user and the template deleted the file, only its managed-state entry is dropped.
"""

import hashlib
import os
import stat
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from .candidate import ComposeCandidate
from .errors import ScafUpdateConflictError, ScafValidationError
from .paths import normalize_relative_path
from .staging import _DIRECTORY_FLAGS, _PARENT_FLAGS, _require_same_directory
from .state_files import ManagedFileState, ProjectState


@dataclass(frozen=True)
class FileSnapshot:
    content: bytes
    mode: int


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


def same_file(left: FileSnapshot, right: FileSnapshot) -> bool:
    return left.content == right.content and left.mode == right.mode


def matches_managed(snapshot: FileSnapshot, managed: ManagedFileState) -> bool:
    digest = hashlib.sha256(snapshot.content).hexdigest()
    return digest == managed.sha256 and snapshot.mode == managed.mode


def _reserved(path: str) -> bool:
    return path.split("/", 1)[0].casefold() in {".scaf", ".git"}


def _check_file_unchanged(expected: os.stat_result, actual: os.stat_result) -> None:
    if (
        not os.path.samestat(expected, actual)
        or actual.st_mode != expected.st_mode
        or actual.st_size != expected.st_size
        or actual.st_mtime_ns != expected.st_mtime_ns
        or actual.st_ctime_ns != expected.st_ctime_ns
    ):
        raise ScafValidationError("Current file changed during inspection.")


def read_file_at(parent_fd: int, name: str, entry: os.stat_result) -> FileSnapshot:
    """Read a freshly lstat'ed regular file without following its name."""
    if not stat.S_ISREG(entry.st_mode):
        if stat.S_ISLNK(entry.st_mode):
            kind = "symlink"
        elif stat.S_ISDIR(entry.st_mode):
            kind = "directory"
        else:
            kind = "special file"
        raise ScafValidationError(f"Expected a regular file, found {kind}.")
    # NONBLOCK also avoids hanging if a regular entry became a FIFO.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    with os.fdopen(fd, "rb") as current:
        _check_file_unchanged(entry, os.fstat(fd))
        snapshot = FileSnapshot(current.read(), stat.S_IMODE(entry.st_mode))
        _check_file_unchanged(entry, os.lstat(name, dir_fd=parent_fd))
    return snapshot


def _require_no_case_alias(
    parent_fd: int, name: str, *, alternate: str | None = None
) -> None:
    folded = name.casefold()
    alias = min(
        (
            entry
            for entry in os.listdir(parent_fd)
            if entry not in (name, alternate) and entry.casefold() == folded
        ),
        default=None,
    )
    if alias is not None:
        raise ScafValidationError(
            f"path component {name!r} collides with existing {alias!r}"
        )


def read_snapshot(
    root: Path, path: str, *, check_case: bool = False, root_fd: int | None = None
) -> FileSnapshot | None:
    """Read a regular managed path, or return None for an absent one.

    Raise ScafValidationError or OSError on unsafe paths or failed reads. The
    descriptor walk avoids following retargeted project ancestors. All open
    entries are verified against their lstat results before use and the path is
    checked again before returning. This is not a lock for later operations.
    With a borrowed root_fd, the caller owns the descriptor and must verify
    that the named root still refers to it before using the result.
    When check_case is set for a newly managed path, reject aliases at each
    component, even if the exact spelling also exists.
    """
    path = normalize_relative_path(path, "managed path")
    if _reserved(path):
        raise ScafValidationError("Path targets reserved project metadata.")
    components = path.split("/")
    directory_flags = _DIRECTORY_FLAGS if check_case else _PARENT_FLAGS

    with ExitStack() as opened:
        pinned_root = None
        if root_fd is None:
            root_entry = root.lstat()
            if not stat.S_ISDIR(root_entry.st_mode):
                kind = (
                    "symlink" if stat.S_ISLNK(root_entry.st_mode) else "not a directory"
                )
                raise ScafValidationError(f"Unsafe project root: {kind}.")
            root_fd = os.open(root, directory_flags)
            opened.callback(os.close, root_fd)
            pinned_root = os.fstat(root_fd)
            _require_same_directory(root_entry, pinned_root, str(root))

        parent_fd = root_fd
        ancestors = []
        for name in components[:-1]:
            if check_case:
                _require_no_case_alias(parent_fd, name)
            try:
                expected = os.lstat(name, dir_fd=parent_fd)
            except FileNotFoundError:
                entry = None
                break
            if not stat.S_ISDIR(expected.st_mode):
                kind = (
                    "symlink" if stat.S_ISLNK(expected.st_mode) else "not a directory"
                )
                raise ScafValidationError(f"Unsafe ancestor: {kind}.")
            directory_fd = os.open(name, directory_flags, dir_fd=parent_fd)
            opened.callback(os.close, directory_fd)
            _require_same_directory(expected, os.fstat(directory_fd), name)
            ancestors.append((parent_fd, name, expected))
            parent_fd = directory_fd
        else:
            name = components[-1]
            if check_case:
                _require_no_case_alias(parent_fd, name)
            try:
                entry = os.lstat(name, dir_fd=parent_fd)
            except FileNotFoundError:
                entry = None

        snapshot = None if entry is None else read_file_at(parent_fd, name, entry)

        if check_case:
            for ancestor_fd, ancestor, _ in ancestors:
                _require_no_case_alias(ancestor_fd, ancestor)
            _require_no_case_alias(parent_fd, name)
        for ancestor_fd, ancestor, expected in ancestors:
            _require_same_directory(
                expected, os.lstat(ancestor, dir_fd=ancestor_fd), ancestor
            )
        if entry is not None:
            _check_file_unchanged(entry, os.lstat(name, dir_fd=parent_fd))
        else:
            try:
                os.lstat(name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            else:
                raise ScafValidationError("Missing path appeared during inspection.")
        if pinned_root is not None:
            _require_same_directory(root.lstat(), pinned_root, str(root))
        return snapshot


def _mark_candidate_case_collisions(
    paths: Iterable[str], conflicts: dict[str, str]
) -> None:
    siblings: dict[tuple[str, ...], dict[str, list[str]]] = {}
    for path in sorted(paths):
        prefix = ()
        for name in path.split("/"):
            prefix += (name.casefold(),)
            siblings.setdefault(prefix, {}).setdefault(name, []).append(path)

    for spellings in siblings.values():
        if len(spellings) == 1:
            continue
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
    previous_folded = {path.casefold(): path for path in previous}
    for new in incoming:
        old = previous_folded.get(new.casefold())
        if old is not None and old != new:
            reason = f"case-only rename from {old!r} to {new!r} is not supported; rename manually"
            conflicts.setdefault(old, reason)
            conflicts.setdefault(new, reason)

    for files, descendants in ((previous, incoming), (incoming, previous)):
        folded = {path.casefold(): path for path in files}
        for path in sorted(descendants):
            parts = path.casefold().split("/")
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
) -> ReconciliationOperation | None:
    if previous is None:
        assert candidate is not None and candidate_state is not None
        if current is None:
            return WriteOperation(path, candidate)
        if same_file(current, candidate):
            return StateOnlyOperation(path, candidate_state)
        raise ScafValidationError("Would overwrite a different unmanaged file.")

    current_matches = current is not None and matches_managed(current, previous)
    if candidate is None:
        if current is None:
            return None
        if current_matches:
            return DeleteOperation(path)
        raise ScafValidationError("Changed locally, deleted in template.")

    assert candidate_state is not None
    if current_matches:
        return WriteOperation(path, candidate)
    if current is not None and same_file(current, candidate):
        return StateOnlyOperation(path, candidate_state)
    if matches_managed(candidate, previous):
        retained = replace(
            candidate_state,
            sha256=previous.sha256,
            mode=previous.mode,
            executable=previous.executable,
            kind=previous.kind,
        )
        return KeepOperation(path, retained)
    if current is None:
        raise ScafValidationError("deleted locally, changed in template")
    raise ScafValidationError("Changed locally and in template.")


def plan_reconciliation(
    previous_state: ProjectState, current_root: Path, candidate: ComposeCandidate
) -> ReconciliationPlan:
    """Compare the managed path union and return a deterministic, read-only plan."""
    previous = {}
    conflicts = {}
    for entry in previous_state.files:
        path = normalize_relative_path(entry.path, "managed path")
        namespace = path.split("/", 1)[0].casefold()
        if namespace == ".git":
            conflicts[entry.path] = (
                "previously managed path under .git is not supported"
            )
        elif namespace != ".scaf":
            previous[entry.path] = entry

    result_files = {entry.path: entry for entry in candidate.state.files}
    for path in result_files.keys() | candidate.files.keys():
        try:
            if _reserved(normalize_relative_path(path, "managed path")):
                raise ScafValidationError("Path targets reserved project metadata.")
        except ScafValidationError as error:
            conflicts.setdefault(path, str(error))
    _mark_candidate_case_collisions(result_files, conflicts)
    _mark_transitions(previous, result_files, conflicts)

    operations = []
    for path in sorted(previous.keys() | result_files.keys()):
        if path in conflicts:
            continue
        record = candidate.files.get(path)
        incoming = (
            FileSnapshot(record.content, stat.S_IMODE(record.mode)) if record else None
        )
        try:
            operation = _plan_path(
                path,
                previous.get(path),
                read_snapshot(current_root, path, check_case=path not in previous),
                incoming,
                result_files.get(path),
            )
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
        candidate.state,
        files=tuple(result_files[path] for path in sorted(result_files)),
    )
    return ReconciliationPlan(tuple(operations), result_state)
