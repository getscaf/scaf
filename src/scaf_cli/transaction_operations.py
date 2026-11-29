"""Apply and reverse individual managed-path operations."""

from .errors import ScafValidationError
from .journal import Operation
from .staging import _require_same_directory
from .transaction_fs import (
    Directory,
    Progress,
    describe,
    require_kind,
    restore_file,
    scratch_name,
)


def apply_operation(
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
                parent.delete_file(name, op.backup, progress=progress)


def verify_operation(root: Directory, op: Operation, progress: Progress) -> None:
    path = root.path / op.path
    with describe("verify applied managed path", path):
        with root.parent(op.path, check_case=op.backup is None) as (parent, name):
            if parent is None:
                raise ScafValidationError("Applied parent directory is missing.")
            progress.require_parent(parent, name)
            if op.kind == "mkdir":
                entry = require_kind(parent, name, is_directory=True)
                if entry is None:
                    raise ScafValidationError("Created directory is missing.")
                _require_same_directory(progress.created[path], entry, name)
                parent.verify_binding()
            else:
                parent.expect_file(name, op.candidate)


def restore_operation(
    root: Directory, identifier: str, op: Operation, progress: Progress | None
) -> None:
    path = root.path / op.path
    with describe("roll back managed path", path):
        with root.parent(op.path, check_case=op.backup is None) as (parent, name):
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
                    scratch_name(identifier, op.number),
                    progress,
                )
                return
            entry = require_kind(parent, name, is_directory=True)
            if progress is not None:
                if path not in progress.created:
                    return
                progress.require_parent(parent, name)
                if entry is not None:
                    _require_same_directory(progress.created[path], entry, name)
            if entry is None:
                parent.sync()
            else:
                parent.rmdir(name, entry, retain_nonempty=True)
