import errno
import os
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import CleanupNote, ScafTransactionError, ScafValidationError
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


def _owner_cleanup_mode(directory: os.stat_result) -> int | None:
    mode = stat.S_IMODE(directory.st_mode)
    accessible = mode | stat.S_IRWXU
    if accessible != mode and directory.st_uid == os.geteuid():
        return accessible
    return None


def _open_cleanup_child(
    parent_fd: int, name: str, entry: os.stat_result, *, repair: bool
) -> int:
    try:
        return os.open(name, DIRECTORY_FLAGS, dir_fd=parent_fd)
    except PermissionError:
        # Without O_PATH, do not risk chmod by name on a replacement entry.
        if not (repair and sys.platform == "linux" and hasattr(os, "O_PATH")):
            raise
        if entry.st_uid != os.geteuid():
            raise
        identity_fd = os.open(name, PARENT_FLAGS, dir_fd=parent_fd)
        try:
            directory = os.fstat(identity_fd)
            require_same_directory(entry, directory, name)
            mode = _owner_cleanup_mode(directory)
            if mode is None:
                raise
            # fchmod cannot act on O_PATH descriptors. This kernel fd reference
            # targets the pinned inode, not any path or symlink from the template.
            os.chmod(f"/proc/self/fd/{identity_fd}", mode)
            return os.open(".", DIRECTORY_FLAGS, dir_fd=identity_fd)
        finally:
            os.close(identity_fd)


def _remove_contents(fd: int, *, repair: bool = False) -> None:
    if repair and (mode := _owner_cleanup_mode(os.fstat(fd))) is not None:
        os.fchmod(fd, mode)
    for name in os.listdir(fd):
        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISDIR(entry.st_mode):
            os.unlink(name, dir_fd=fd)
            continue
        child_fd = _open_cleanup_child(fd, name, entry, repair=repair)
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
def owned_directory(
    parent_fd: int,
    name: str,
    *,
    label: str,
    pin_identity: bool = False,
    allocation_error: str | None = None,
) -> Iterator[tuple[int, os.stat_result]]:
    """Adopt a just-created directory, removing only the verified inode on failure."""
    expected = verified_fd = None
    with ExitStack() as opened:
        try:
            try:
                # Record identity before any open that may need read permission.
                # Same-user replacement between mkdir and stat is out of scope.
                expected = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if pin_identity and sys.platform == "linux" and hasattr(os, "O_PATH"):
                    identity_fd = os.open(name, PARENT_FLAGS, dir_fd=parent_fd)
                    opened.callback(os.close, identity_fd)
                    require_same_directory(expected, os.fstat(identity_fd), name)
                    fd = os.open(".", DIRECTORY_FLAGS, dir_fd=identity_fd)
                else:
                    fd = os.open(name, DIRECTORY_FLAGS, dir_fd=parent_fd)
                opened.callback(os.close, fd)
                require_same_directory(expected, os.fstat(fd), name)
            except OSError as error:
                if allocation_error is not None:
                    raise ScafTransactionError(
                        f"{allocation_error}: {error}"
                    ) from error
                raise
            verified_fd = fd
            yield verified_fd, expected
        except BaseException as error:
            if expected is not None:
                try:
                    if verified_fd is None:
                        # Rendering has not started, even if the open failed.
                        rmdir_verified(name, parent_fd, expected)
                    else:
                        remove_verified_directory(
                            name, parent_fd, expected, verified_fd
                        )
                except (OSError, RecursionError) as cleanup_error:
                    # Entry names may come from rendered values. Report only the
                    # staging/destination path and the OS error description.
                    detail = (
                        getattr(cleanup_error, "strerror", None)
                        or type(cleanup_error).__name__
                    )
                    note = CleanupNote(f"Cannot remove {label}: {detail}")
                    if hasattr(error, "add_note"):
                        error.add_note(note)
                    else:  # Python 3.10, read explicitly at the CLI boundary.
                        error.__notes__ = [note]
            raise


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
        with owned_directory(
            parent_fd,
            name,
            label=f"copy destination '{destination}'",
            pin_identity=True,
        ):
            yield
    finally:
        os.close(parent_fd)
