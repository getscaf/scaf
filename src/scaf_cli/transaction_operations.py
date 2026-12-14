"""Apply and reverse individual managed-path operations."""

from .errors import ScafValidationError
from .journal import Operation
from .managed_paths import require_same_directory
from .transaction_fs import (
    Directory,
    NameCheck,
    Progress,
    describe,
    require_kind,
    require_restorable,
    restore_file,
    scratch_name,
)


def apply_operation(
    root: Directory, identifier: str, op: Operation, progress: Progress
) -> None:
    with describe(f"{op.kind} managed path", root.path / op.path):
        with root.parent(op.path, name_check="alias") as (parent, name):
            if parent is None:
                raise ScafValidationError(
                    "Expected prepared parent directory is missing."
                )
            if op.kind == "mkdir":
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
                )
            else:
                parent.delete_file(
                    name, op.backup, progress=progress, name_check="alias"
                )


def verify_operation(root: Directory, op: Operation, progress: Progress) -> None:
    path = root.path / op.path
    with describe("verify applied managed path", path):
        with root.parent(op.path, name_check="spelling", check_leaf=False) as (
            parent,
            name,
        ):
            if parent is None:
                raise ScafValidationError("Applied parent directory is missing.")
            progress.require_parent(parent, name)
            if op.kind == "mkdir":
                parent.check_name(name, "spelling")
                entry = require_kind(parent, name, is_directory=True)
                if entry is None:
                    raise ScafValidationError("Created directory is missing.")
                require_same_directory(progress.created[path], entry, name)
                parent.verify_binding()
            else:
                parent.expect_file(
                    name,
                    op.candidate,
                    name_check="exact" if op.kind == "delete" else "spelling",
                )


def check_restore_operation(
    root: Directory, op: Operation, progress: Progress | None
) -> None:
    path = root.path / op.path
    if op.kind == "mkdir" or (progress is not None and path not in progress.mutated):
        return
    with describe("check rollback for managed path", path):
        with root.parent(op.path, name_check=_name_check(op), check_leaf=False) as (
            parent,
            name,
        ):
            if parent is None:
                if op.backup is not None or progress is not None:
                    raise ScafValidationError("Managed ancestor is missing.")
                return
            if progress is not None:
                progress.require_parent(parent, name)
            parent.verify_binding()
            current = parent.snapshot(name, name_check="exact")
            require_restorable(current, op.backup, op.candidate)
            if current is None and op.backup is not None:
                # Restoring a deleted file will need to create its exact name.
                parent.check_name(name, "spelling")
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
        with root.parent(
            op.path,
            name_check=_name_check(op) if restore_target else None,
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
            if op.kind != "mkdir":
                restore_file(
                    parent,
                    name,
                    op.backup,
                    op.candidate,
                    scratch,
                    progress,
                )
                return
            entry = require_kind(parent, name, is_directory=True)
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
