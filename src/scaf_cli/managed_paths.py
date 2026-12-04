import errno
import os
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import ScafTransactionError, ScafValidationError
from .paths import normalize_relative_path

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
PARENT_FLAGS = (
    getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    if sys.platform == "linux"
    else DIRECTORY_FLAGS
)


@dataclass(frozen=True)
class PathFacts:
    path: Path
    kind: Literal["missing", "regular", "directory", "symlink", "other"]
    mode: int | None


def normalized_file_mode(mode: int) -> int:
    """Use Git's regular file modes, which track only owner execute permission."""
    return 0o755 if mode & stat.S_IXUSR else 0o644


def _inspect(path: Path) -> PathFacts:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return PathFacts(path, "missing", None)
    if stat.S_ISREG(mode):
        kind = "regular"
    elif stat.S_ISDIR(mode):
        kind = "directory"
    elif stat.S_ISLNK(mode):
        kind = "symlink"
    else:
        kind = "other"
    return PathFacts(path, kind, stat.S_IMODE(mode))


def _checked_path(project_root: Path, relative_path: str) -> Path:
    parts = normalize_relative_path(relative_path, "managed path").split("/")
    ancestor = project_root
    for part in parts:
        facts = _inspect(ancestor)
        if facts.kind == "missing":
            break
        if facts.kind != "directory":
            raise ScafValidationError(
                f"Unsafe ancestor '{ancestor}' of '{relative_path}': {facts.kind}."
            )
        ancestor /= part
    return project_root.joinpath(*parts)


def require_safe_ancestors(project_root: Path, relative_path: str) -> None:
    _checked_path(project_root, relative_path)


def inspect_managed_path(project_root: Path, relative_path: str) -> PathFacts:
    return _inspect(_checked_path(project_root, relative_path))


def require_same_directory(
    expected: os.stat_result, actual: os.stat_result, name: str
) -> None:
    if not os.path.samestat(expected, actual):
        raise OSError(errno.ESTALE, "Directory identity changed during cleanup", name)


def rmdir_verified(
    name: str,
    parent_fd: int,
    expected: os.stat_result,
    *,
    rmdir: Callable[..., None] | None = None,
) -> None:
    actual = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    require_same_directory(expected, actual, name)
    (rmdir or os.rmdir)(name, dir_fd=parent_fd)


def _remove_contents(fd: int, *, repair: bool = False) -> None:
    if repair:
        directory = os.fstat(fd)
        mode = stat.S_IMODE(directory.st_mode)
        accessible = mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
        if accessible != mode and directory.st_uid == os.geteuid():
            os.fchmod(fd, accessible)
    for name in os.listdir(fd):
        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISDIR(entry.st_mode):
            os.unlink(name, dir_fd=fd)
            continue
        child_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
        try:
            require_same_directory(entry, os.fstat(child_fd), name)
            _remove_contents(child_fd, repair=repair)
            rmdir_verified(name, fd, entry)
        finally:
            os.close(child_fd)


def remove_verified_directory(
    name: str, parent_fd: int, expected: os.stat_result, fd: int
) -> None:
    try:
        actual = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    require_same_directory(expected, actual, name)
    require_same_directory(expected, os.fstat(fd), name)
    try:
        _remove_contents(fd)
    except PermissionError:
        _remove_contents(fd, repair=True)
    rmdir_verified(name, parent_fd, expected)


@contextmanager
def claim_copy_destination(destination: Path) -> Iterator[None]:
    """Create the real Copier destination exclusively, removing only our inode on failure."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    parent = destination.parent.resolve(strict=True)
    parent_fd = os.open(parent, PARENT_FLAGS)
    name = destination.name
    try:
        try:
            # Preserve the normal mkdir/umask mode of a native Copier destination.
            os.mkdir(name, dir_fd=parent_fd)
        except FileExistsError as error:
            raise ScafValidationError(
                f"Destination '{destination}' already exists."
            ) from error
        expected = identity_fd = directory_fd = None
        ready = False
        try:
            # Record the identity before any open that may need read permission.
            # The mkdir-to-stat window has the same threat model as stage_create.
            expected = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if sys.platform == "linux" and hasattr(os, "O_PATH"):
                identity_fd = os.open(name, PARENT_FLAGS, dir_fd=parent_fd)
                require_same_directory(expected, os.fstat(identity_fd), name)
                directory_fd = os.open(".", DIRECTORY_FLAGS, dir_fd=identity_fd)
            else:
                directory_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=parent_fd)
            require_same_directory(expected, os.fstat(directory_fd), name)
            ready = True
            yield
        except BaseException as error:
            if expected is not None:
                try:
                    if ready:
                        remove_verified_directory(
                            name, parent_fd, expected, directory_fd
                        )
                    else:
                        # Rendering has not started: an empty directory can be
                        # removed via the parent even when it cannot be opened.
                        rmdir_verified(name, parent_fd, expected)
                except (OSError, RecursionError) as cleanup_error:
                    note = f"Cannot remove copy destination '{destination}': {cleanup_error}"
                    if not hasattr(error, "add_note"):  # Python 3.10
                        raise error from ScafTransactionError(note)
                    error.add_note(note)
            raise
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
            if identity_fd is not None:
                os.close(identity_fd)
    finally:
        os.close(parent_fd)
