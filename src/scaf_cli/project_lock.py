"""Non-blocking project lock with pinned root and metadata directories."""

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from . import transaction_fs
from .errors import ScafTransactionError, ScafValidationError
from .managed_paths import require_same_directory
from .transaction_fs import Directory, describe, open_project_root, require_kind

_LOCK = "scaf.lock"


@dataclass(frozen=True)
class LockedProject:
    root: Directory
    metadata: Directory
    lock_fd: int
    pid: int

    def validate(self) -> None:
        with describe("verify project lock", self.metadata.path / _LOCK):
            require_same_directory(
                self.root.path.lstat(), os.fstat(self.root.fd), str(self.root.path)
            )
            require_same_directory(
                os.lstat(".scaf", dir_fd=self.root.fd),
                os.fstat(self.metadata.fd),
                ".scaf",
            )
            require_same_directory(
                os.lstat(_LOCK, dir_fd=self.metadata.fd), os.fstat(self.lock_fd), _LOCK
            )


_held: ContextVar[tuple[LockedProject, ...]] = ContextVar(
    "scaf_project_locks", default=()
)


def require_project_lock(project_root: Path) -> LockedProject:
    path = project_root.absolute()
    for project in reversed(_held.get()):
        if project.pid == os.getpid() and project.root.path == path:
            project.validate()
            return project
    raise ScafTransactionError(
        f"Hold the project lock {str(path / '.scaf' / _LOCK)!r} before starting transaction work."
    )


@contextmanager
def project_lock(project_root: Path) -> Iterator[None]:
    """Hold an exclusive OS lock; the lock file is never removed."""
    with open_project_root(project_root) as root:
        with _locked_metadata(root) as project:
            token = _held.set((*_held.get(), project))
            try:
                yield
            finally:
                _held.reset(token)


@contextmanager
def _locked_metadata(root: Directory) -> Iterator[LockedProject]:
    path = root.path / ".scaf" / _LOCK
    with ExitStack() as opened:
        with describe("lock project at", path):
            metadata = opened.enter_context(root.child(".scaf", missing_ok=True))
        if metadata is None:
            raise ScafValidationError(
                "This command must run from a Compose project root."
            )
        with describe("lock project at", path):
            metadata.verify_binding()
            entry = require_kind(metadata, _LOCK)
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            if entry is None:
                fd = transaction_fs.file_ops.open_create(
                    _LOCK, flags, 0o600, dir_fd=metadata.fd, path=path
                )
            else:
                fd = os.open(_LOCK, flags, dir_fd=metadata.fd)
            opened.callback(os.close, fd)
            project = LockedProject(root, metadata, fd, os.getpid())
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ScafValidationError("Lock is not a regular file.")
            if entry is not None:
                require_same_directory(entry, os.fstat(fd), _LOCK)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ScafTransactionError(
                    f"Another Scaf process is using the project lock {str(path)!r}."
                ) from None
            opened.callback(_release, project)
            project.validate()
            if entry is None:
                transaction_fs.file_ops.fsync(fd, path=path)
                metadata.sync()
        yield project


def _release(project: LockedProject) -> None:
    if project.pid == os.getpid():
        with describe("release project lock", project.metadata.path / _LOCK):
            fcntl.flock(project.lock_fd, fcntl.LOCK_UN)
