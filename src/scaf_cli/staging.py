import errno
import os
import stat
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from .atomic_fs import rename_directory_noreplace
from .errors import ScafTransactionError, ScafValidationError
from .inventory import FileRecord
from .managed_paths import require_safe_ancestors
from .state_files import ProjectState, managed_state_path, write_project_state

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def write_candidate(
    staging_root: Path, files: Mapping[str, FileRecord], state: ProjectState
) -> None:
    """Materialize a composed candidate in an isolated, freshly created directory."""
    for path, record in sorted(files.items()):
        relative = managed_state_path(path)
        require_safe_ancestors(staging_root, relative)
        target = staging_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(record.content)
        target.chmod(stat.S_IMODE(record.mode))
    write_project_state(staging_root, state)


def commit_create(staging_root: Path, destination: Path) -> None:
    """Move a complete candidate into place without overwriting another path."""
    if os.path.lexists(destination):
        raise ScafTransactionError(
            f"Cannot rename '{staging_root}' to '{destination}': destination already exists."
        )
    rename_directory_noreplace(staging_root, destination)


def _require_same_directory(
    expected: os.stat_result, actual: os.stat_result, name: str
) -> None:
    if not os.path.samestat(expected, actual):
        raise OSError(errno.ESTALE, "Directory identity changed during cleanup", name)


def _rmdir_verified(name: str, parent_fd: int, expected: os.stat_result) -> None:
    actual = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    _require_same_directory(expected, actual, name)
    os.rmdir(name, dir_fd=parent_fd)


def _remove_contents(fd: int, *, repair: bool = False) -> None:
    if repair:
        directory = os.fstat(fd)
        mode = stat.S_IMODE(directory.st_mode)
        writable = mode | stat.S_IWUSR | stat.S_IXUSR
        if writable != mode and directory.st_uid == os.geteuid():
            os.fchmod(fd, writable)
    for name in os.listdir(fd):
        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISDIR(entry.st_mode):
            os.unlink(name, dir_fd=fd)
            continue
        child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
        try:
            _require_same_directory(entry, os.fstat(child_fd), name)
            _remove_contents(child_fd, repair=repair)
            _rmdir_verified(name, fd, entry)
        finally:
            os.close(child_fd)


def _remove_staging(staging_root: Path, expected: os.stat_result) -> None:
    parent_fd = os.open(staging_root.parent, _DIRECTORY_FLAGS)
    try:
        try:
            fd = os.open(staging_root.name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            return
        try:
            _require_same_directory(expected, os.fstat(fd), staging_root.name)
            try:
                _remove_contents(fd)
            except PermissionError:
                _remove_contents(fd, repair=True)
            _rmdir_verified(staging_root.name, parent_fd, expected)
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def stage_create(destination: Path, render: Callable[[Path], None]) -> None:
    """Give the caller an isolated sibling to build and finalize before commit."""
    if "\x00" in str(destination):
        raise ScafValidationError(f"Destination {str(destination)!r} contains NUL.")
    destination = destination.absolute()
    if os.path.lexists(destination):
        raise ScafValidationError(f"Destination '{destination}' already exists.")
    parent_error = f"Destination parent '{destination.parent}' is not a directory."
    try:
        parent = destination.parent.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ScafValidationError(parent_error) from error
    if not parent.is_dir():
        raise ScafValidationError(parent_error)

    staging_root = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.scaf-", dir=parent)
    )
    # Keep the inode alive so replacing the directory cannot recycle its identity.
    staging_fd = os.open(staging_root, _DIRECTORY_FLAGS)
    try:
        expected = os.fstat(staging_fd)
        try:
            render(staging_root)
            commit_create(staging_root, destination)
        except BaseException as error:
            try:
                _remove_staging(staging_root, expected)
            except (OSError, RecursionError) as cleanup_error:
                note = (
                    f"Cannot remove staging directory '{staging_root}': {cleanup_error}"
                )
                if not hasattr(error, "add_note"):  # Python 3.10
                    raise error from ScafTransactionError(note)
                error.add_note(note)
            raise
    finally:
        os.close(staging_fd)
