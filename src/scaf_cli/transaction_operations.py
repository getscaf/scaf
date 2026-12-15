"""Apply and reverse individual managed-path operations."""

from dataclasses import replace
from pathlib import Path

from .atomic_fs import rename_directory_noreplace
from .errors import ScafValidationError
from .journal import Operation
from .managed_paths import require_same_directory
from .paths import path_prefixes
from .transaction_fs import (
    Directory,
    NameCheck,
    Progress,
    describe,
    remove_scratch,
    require_kind,
    require_restorable,
    restore_file,
    scratch_name,
)


def apply_operation(
    root: Directory, identifier: str, op: Operation, progress: Progress
) -> None:
    with describe(f"{op.kind} managed path", root.path / op.path):
        with root.parent(
            op.path, name_check="alias", check_leaf=op.kind != "rename-dir"
        ) as (parent, name):
            if parent is None:
                raise ScafValidationError(
                    "Expected prepared parent directory is missing."
                )
            if op.kind == "rename-dir":
                old, scratch = Path(op.source).name, scratch_name(identifier, op.number)
                progress.record_parent(parent, name)
                if _directory_location(parent, op, scratch) != old:
                    raise ScafValidationError(
                        "Expected original directory spelling is missing."
                    )
                with parent.child(old) as directory:
                    _require_empty_shell(directory)
                _move_directory(parent, op, old, scratch, progress)
                _move_directory(parent, op, scratch, name, progress)
            elif op.kind == "mkdir":
                if parent.entry(name) is not None:
                    raise ScafValidationError("Directory target is no longer absent.")
                parent.mkdir(name, 0o777, progress)
            elif op.kind == "write":
                parent.expect_file(name, op.backup)
                parent.write(
                    name,
                    op.candidate,
                    scratch=scratch_name(identifier, op.number),
                    progress=progress,
                    before=op.backup,
                    single_link=op.backup is not None
                    and root.has_case_transition(op.path),
                )
            else:
                parent.delete_file(
                    name,
                    op.backup,
                    progress=progress,
                    name_check="alias",
                    inode=op.delete_inode,
                )


def verify_operation(root: Directory, op: Operation, progress: Progress) -> None:
    path = root.path / op.path
    if op.kind == "delete" and _has_transition(root, op):
        with describe("verify deleted managed path", path):
            with root.parent(op.path, name_check="transition", check_leaf=False) as (
                parent,
                name,
            ):
                if parent is not None:
                    progress.require_parent(parent, name)
                    parent.expect_file(name, None, name_check="transition")
        return
    with describe("verify applied managed path", path):
        name_check = "alias" if _has_transition(root, op) else "spelling"
        with root.parent(op.path, name_check=name_check, check_leaf=False) as (
            parent,
            name,
        ):
            if parent is None:
                raise ScafValidationError("Applied parent directory is missing.")
            progress.require_parent(parent, name)
            if op.kind == "rename-dir":
                parent.check_name(name, "alias")
                _require_directory_identity(parent, name, op)
            elif op.kind == "mkdir":
                parent.check_name(name, "spelling")
                entry = require_kind(parent, name, is_directory=True)
                if entry is None:
                    raise ScafValidationError("Created directory is missing.")
                require_same_directory(progress.created[path], entry, name)
                parent.verify_binding()
            else:
                parent.expect_file(name, op.candidate, name_check=name_check)


def check_restore_operation(
    root: Directory, op: Operation, progress: Progress | None, identifier: str
) -> None:
    path = root.path / op.path
    if op.kind == "mkdir" or (progress is not None and path not in progress.mutated):
        return
    with describe("check rollback for managed path", path):
        check = "transition" if _has_transition(root, op) else _name_check(op)
        with root.parent(op.path, name_check=check, check_leaf=False) as (
            parent,
            name,
        ):
            if parent is None:
                if not _has_transition(root, op, ancestors_only=True) and (
                    op.backup is not None or progress is not None
                ):
                    raise ScafValidationError("Managed ancestor is missing.")
                return
            if progress is not None:
                progress.require_parent(parent, name)
            parent.verify_binding()
            if op.kind == "rename-dir":
                _directory_location(parent, op, scratch_name(identifier, op.number))
            else:
                current = parent.snapshot(
                    name,
                    name_check="transition" if check == "transition" else "spelling",
                )
                require_restorable(current, op.backup, op.candidate)
            parent.verify_binding()


def restore_operation(
    root: Directory, identifier: str, op: Operation, progress: Progress | None
) -> None:
    path = root.path / op.path
    scratch = scratch_name(identifier, op.number)
    if progress is not None and not progress.needs_restore(path, scratch):
        return
    restore_target = progress is None or path in progress.mutated
    with describe("roll back managed path", path):
        transition = _has_transition(root, op)
        with root.parent(
            op.path,
            name_check=(
                ("transition" if transition else _name_check(op))
                if restore_target
                else None
            ),
            check_leaf=op.kind == "mkdir",
        ) as (
            parent,
            name,
        ):
            if parent is None:
                if op.backup is not None or (
                    progress is not None and path in progress.parents
                ):
                    raise ScafValidationError("Managed ancestor is missing.")
                return
            if op.kind == "rename-dir":
                if progress is not None:
                    progress.require_parent(parent, name)
                old = Path(op.source).name
                current = _directory_location(parent, op, scratch)
                if current != old:
                    with parent.child(current) as directory:
                        _require_empty_shell(directory)
                    if current != scratch:
                        _move_directory(parent, op, current, scratch)
                    _move_directory(parent, op, scratch, old)
                return
            if op.kind != "mkdir":
                if (
                    transition
                    and op.backup is None
                    and not parent.check_name(name, "transition")
                ):
                    if progress is not None:
                        progress.require_parent(parent, name)
                    remove_scratch(parent, scratch, progress)
                    parent.sync()
                    return
                restore_file(
                    parent,
                    name,
                    op.backup,
                    op.candidate,
                    scratch,
                    progress,
                    name_check="alias" if transition else "spelling",
                )
                return
            entry = (
                None
                if transition and not parent.check_name(name, "transition")
                else require_kind(parent, name, is_directory=True)
            )
            if progress is not None:
                progress.require_parent(parent, name)
                if entry is not None:
                    expected = progress.created.get(path)
                    if expected is None:
                        raise ScafValidationError(
                            "Created directory identity is unknown."
                        )
                    require_same_directory(expected, entry, name)
            if entry is None:
                parent.sync()
            else:
                parent.rmdir(name, entry, retain_nonempty=True)


def _name_check(op: Operation) -> NameCheck:
    return "alias" if op.backup is None else "spelling"


def _has_transition(
    root: Directory, op: Operation, *, ancestors_only: bool = False
) -> bool:
    if not root.alternates:
        return False
    return (not ancestors_only and root.path / op.path in root.alternates) or any(
        root.path / prefix in root.alternates for prefix in path_prefixes(op.path)
    )


def _require_directory_identity(parent: Directory, name: str, op: Operation) -> None:
    entry = require_kind(parent, name, is_directory=True)
    if entry is None or (entry.st_dev, entry.st_ino) != op.directory_inode:
        raise ScafValidationError(f"Directory identity changed for {name!r}.")


def _directory_location(parent: Directory, op: Operation, scratch: str) -> str:
    old, new = Path(op.source).name, Path(op.path).name
    # Use the old spelling at this parent, even if the parent's own spelling changed.
    view = replace(parent, alternates={parent.path / old: new, parent.path / new: old})
    names = [name for name in (old, new) if view.check_name(name, "transition")]
    if parent.check_name(scratch, "alias"):
        names.append(scratch)
    if len(names) != 1:
        raise ScafValidationError(f"Cannot identify the directory for {op.path!r}.")
    _require_directory_identity(parent, names[0], op)
    return names[0]


def _require_empty_shell(directory: Directory) -> None:
    for name in directory.names():
        directory.check_name(name, "alias")
        with directory.child(name) as child:
            _require_empty_shell(child)


def _move_directory(
    parent: Directory,
    op: Operation,
    source: str,
    destination: str,
    progress: Progress | None = None,
) -> None:
    with parent.child(source) as directory:
        if directory.inode() != op.directory_inode:
            raise ScafValidationError(f"Directory identity changed for {source!r}.")
        parent.verify_binding()
        parent.check_path_names(source, "alias")
        if parent.check_name(destination, "alias"):
            raise ScafValidationError(f"Directory destination {destination!r} exists.")
        parent.verify_child(directory)
        rename_directory_noreplace(
            parent.path / source,
            parent.path / destination,
            parent_fd=parent.fd,
            require_descriptor=True,
        )
        if progress is not None:
            progress.mutated.add(parent.path / Path(op.path).name)
        parent.sync()
