"""Plan updates without mutating the working tree.

Treat absence as a file value: a new, absent path is written; a local deletion
is kept if the template is unchanged and conflicts if it changed. If both the
user and the template deleted the file, only its managed-state entry is dropped.
"""

import hashlib
import stat
from collections.abc import Iterable, Mapping
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path

from .errors import ScafUpdateConflictError, ScafValidationError
from .inventory import FileRecord
from .managed_paths import normalized_file_mode
from .paths import (
    NameTransition,
    SpellingTransitions,
    case_alias_groups,
    normalize_relative_path,
    path_key,
    path_prefixes,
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
    transitions: SpellingTransitions = field(default_factory=SpellingTransitions)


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
    transitions: Mapping[Path, NameTransition] | None = None,
    probe_transitions_in_parents: bool = False,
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
        if transitions:
            directory = replace(directory, transitions=transitions)
        if probe_transitions_in_parents and directory.transition(
            path, ancestors_only=True
        ):
            name_check = "transition"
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
                    path, f"Candidate case collision: {name!a} and {alias!a}."
                )


def _mark_transitions(
    previous: Mapping[str, ManagedFileState],
    incoming: Mapping[str, ManagedFileState],
    conflicts: dict[str, str],
) -> None:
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


def _saved_normalized_parent_will_move(
    root: Path, path: str, transitions: SpellingTransitions, inspection: PathInspection
) -> bool:
    aliases = transitions.directories.normalized_aliases
    parents = [prefix for prefix in path_prefixes(path) if prefix in aliases]
    if not parents:
        return False
    with open_project_root(root, inspection=inspection) as directory:
        probe = replace(directory, transitions=transitions.names)
        for old in parents:
            new_name = Path(aliases[old]).name
            with probe.parent(old, name_check="transition", check_leaf=False) as (
                parent,
                name,
            ):
                if (
                    parent is not None
                    and name != new_name
                    and parent.check_name(name, "transition")
                    and not parent.check_name(
                        new_name,
                        "transition",
                        transition=NameTransition("normalization", name),
                    )
                ):
                    parent.verify_binding()
                    return True
    return False


def _has_colliding_path(root: Path, path: str, inspection: PathInspection) -> bool:
    """Check for a mixed spelling without reading a file at that spelling."""
    *parts, leaf = path.split("/")
    with ExitStack() as opened:
        parent = opened.enter_context(open_project_root(root, inspection=inspection))
        for part in parts:
            names = inspection.spellings(parent, path_key(part))
            if not names:
                parent.verify_binding()
                return False
            if len(names) > 1:
                first, second, *_ = sorted(names)
                raise PathSiblingError(first, second)
            parent = opened.enter_context(parent.child(next(iter(names))))
        exists = bool(inspection.spellings(parent, path_key(leaf)))
        parent.verify_binding()
        return exists


def _plan_spelling_change(
    old: str,
    new: str,
    previous: ManagedFileState,
    before: FileSnapshot | None,
    at_new: FileSnapshot | None,
    candidate: FileSnapshot,
    result: ManagedFileState,
) -> tuple[ReconciliationOperation, ...]:
    if before is not None and at_new is not None:
        raise ScafValidationError(f"Both {old!a} and {new!a} exist.")
    if at_new is not None:
        if _same_managed_file(at_new, candidate):
            return (StateOnlyOperation(new, result),)
        if matches_managed(at_new, previous):
            return (WriteOperation(new, candidate),)
    elif before is None:
        raise ScafValidationError(f"{old!r} was deleted locally, renamed in template.")
    elif matches_managed(before, previous):
        return DeleteOperation(old), WriteOperation(new, candidate)
    raise ScafValidationError(f"{old!r} was changed locally and renamed in template.")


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

    transitions = SpellingTransitions.between(previous, result_files)
    pairs = transitions.files.pairs
    old_by_new = {new: old for old, new in pairs.items()}
    operations = []
    inspection = PathInspection()
    for path in sorted(previous.keys() | result_files.keys()):
        if path in conflicts or path in pairs:
            continue
        record = candidate_files.get(path)
        incoming = (
            FileSnapshot(record.content, stat.S_IMODE(record.mode)) if record else None
        )
        prior_path = old_by_new.get(path, path)
        if prior_path in conflicts:
            continue
        try:
            if prior_path in transitions.files.case_renames:
                assert incoming is not None
                before, at_new = (
                    read_snapshot(
                        current_root,
                        name,
                        inspection=inspection,
                        name_check="transition",
                        transitions=transitions.names,
                    )
                    for name in (prior_path, path)
                )
                if (
                    before is None
                    and at_new is None
                    and _has_colliding_path(current_root, prior_path, inspection)
                ):
                    raise ScafValidationError(
                        f"{prior_path!r} has a different local spelling, renamed in template."
                    )
                operations.extend(
                    _plan_spelling_change(
                        prior_path,
                        path,
                        previous[prior_path],
                        before,
                        at_new,
                        incoming,
                        result_files[path],
                    )
                )
                continue
            spelling_changed = False
            sibling = None
            try:
                try:
                    current = read_snapshot(
                        current_root,
                        path,
                        inspection=inspection,
                        name_check="transition" if prior_path != path else "alias",
                        transitions=transitions.names,
                        probe_transitions_in_parents=path not in previous,
                    )
                except PathSiblingError as error:
                    if path not in previous:
                        raise
                    # Read only the exact entry to see whether we can leave it alone.
                    sibling = error
                    current = read_snapshot(
                        current_root, path, inspection=inspection, name_check="spelling"
                    )
            except PathSpellingError:
                if prior_path not in previous:
                    raise
                # Treat a local spelling change as a modification, not as a
                # deletion or as a byte-for-byte match. Do not read the alias.
                current = None
                spelling_changed = True
            if (
                current is None
                and not spelling_changed
                and prior_path in transitions.files.normalized_aliases
            ):
                before = read_snapshot(
                    current_root,
                    prior_path,
                    inspection=inspection,
                    name_check="transition",
                    transitions=transitions.names,
                )
                if before is not None or _saved_normalized_parent_will_move(
                    current_root, prior_path, transitions, inspection
                ):
                    # A physical rename still conflicts if its file is missing locally.
                    assert incoming is not None
                    operations.extend(
                        _plan_spelling_change(
                            prior_path,
                            path,
                            previous[prior_path],
                            before,
                            None,
                            incoming,
                            result_files[path],
                        )
                    )
                    continue
            operation = _plan_path(
                path,
                previous.get(prior_path),
                current,
                incoming,
                result_files.get(path),
                spelling_changed=spelling_changed,
            )
            if sibling is not None and isinstance(
                operation, (WriteOperation, DeleteOperation)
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
    return ReconciliationPlan(tuple(operations), result_state, transitions)
