import errno
import os
import secrets
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from .atomic_fs import rename_directory_noreplace
from .errors import ScafTransactionError, ScafValidationError
from .inventory import FileRecord
from .managed_paths import require_safe_ancestors
from .state_files import ProjectState, managed_state_path, write_project_state

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_PARENT_FLAGS = (
    getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    if sys.platform == "linux"
    else _DIRECTORY_FLAGS
)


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


def _entry_exists(name: str, parent_fd: int) -> bool:
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        # As with lexists(), leave other lookup errors to the actual operation.
        return False
    return True


def commit_create(
    staging_root: Path, destination: Path, *, parent_fd: int | None = None
) -> None:
    """Move a complete candidate into place without overwriting another path."""
    exists = (
        os.path.lexists(destination)
        if parent_fd is None
        else _entry_exists(destination.name, parent_fd)
    )
    if exists:
        raise ScafTransactionError(
            f"Cannot rename '{staging_root}' to '{destination}': destination already exists."
        )
    if parent_fd is None:
        rename_directory_noreplace(staging_root, destination)
    else:
        rename_directory_noreplace(staging_root, destination, parent_fd=parent_fd)


def _require_same_directory(
    expected: os.stat_result, actual: os.stat_result, name: str
) -> None:
    if not os.path.samestat(expected, actual):
        raise OSError(errno.ESTALE, "Directory identity changed during cleanup", name)


def _rmdir_verified(
    name: str,
    parent_fd: int,
    expected: os.stat_result,
    *,
    rmdir: Callable[..., None] | None = None,
) -> None:
    actual = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    _require_same_directory(expected, actual, name)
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
        child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
        try:
            _require_same_directory(entry, os.fstat(child_fd), name)
            _remove_contents(child_fd, repair=repair)
            _rmdir_verified(name, fd, entry)
        finally:
            os.close(child_fd)


def _remove_verified_directory(
    name: str, parent_fd: int, expected: os.stat_result, fd: int
) -> None:
    try:
        actual = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    _require_same_directory(expected, actual, name)
    _require_same_directory(expected, os.fstat(fd), name)
    try:
        _remove_contents(fd)
    except PermissionError:
        _remove_contents(fd, repair=True)
    _rmdir_verified(name, parent_fd, expected)


def _creation_mode() -> int:
    # POSIX only exposes umask via a setter. Read it in a child so no other
    # thread can create a file while the parent process's mask is cleared.
    mask = subprocess.check_output(  # nosec B603
        [sys.executable, "-I", "-S", "-c", "import os; print(os.umask(0))"]
    )
    return 0o777 & ~int(mask)


@contextmanager
def claim_copy_destination(destination: Path) -> Iterator[None]:
    """Create the real Copier destination exclusively, removing only our inode on failure."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    parent = destination.parent.resolve(strict=True)
    parent_fd = os.open(parent, _PARENT_FLAGS)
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
                identity_fd = os.open(name, _PARENT_FLAGS, dir_fd=parent_fd)
                _require_same_directory(expected, os.fstat(identity_fd), name)
                directory_fd = os.open(".", _DIRECTORY_FLAGS, dir_fd=identity_fd)
            else:
                directory_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
            _require_same_directory(expected, os.fstat(directory_fd), name)
            ready = True
            yield
        except BaseException as error:
            if expected is not None:
                try:
                    if ready:
                        _remove_verified_directory(
                            name, parent_fd, expected, directory_fd
                        )
                    else:
                        # Rendering has not started: an empty directory can be
                        # removed via the parent even when it cannot be opened.
                        _rmdir_verified(name, parent_fd, expected)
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


def _verify_render_paths(
    staging_root: Path, destination: Path, parent_fd: int, expected: os.stat_result
) -> None:
    # The renderer writes by pathname, but commit and cleanup use pinned descriptors.
    parent = staging_root.parent
    message = (
        f"Cannot rename '{staging_root}' to '{destination}': "
        f"staging directory or resolved parent '{parent}' changed during rendering."
    )
    try:
        stage_matches = os.path.samestat(staging_root.lstat(), expected)
        parent_matches = os.path.samestat(parent.lstat(), os.fstat(parent_fd))
    except OSError as error:
        raise ScafTransactionError(message) from error
    if not (stage_matches and parent_matches):
        raise ScafTransactionError(message)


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
        parent_fd = os.open(parent, _PARENT_FLAGS)
    except (OSError, RuntimeError) as error:
        raise ScafValidationError(parent_error) from error

    try:
        if _entry_exists(destination.name, parent_fd):
            raise ScafValidationError(f"Destination '{destination}' already exists.")
        while True:
            name = f".{destination.name}.scaf-{secrets.token_urlsafe(6)}"
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                continue
            break
        # The brief mkdir-to-open window is accepted: protection against a
        # same-user adversary racing entries inside the pinned parent is out of scope.
        staging_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        try:
            # Keep the inode alive so replacing the directory cannot recycle its identity.
            expected = os.fstat(staging_fd)
            staging_root = parent / name
            try:
                render(staging_root)
                try:
                    mode = _creation_mode()
                    _verify_render_paths(staging_root, destination, parent_fd, expected)
                    os.fchmod(staging_fd, mode)
                except (OSError, subprocess.CalledProcessError, ValueError):
                    raise ScafTransactionError(
                        f"Cannot set permissions on staged project {str(staging_root)!r}."
                    ) from None
                commit_create(staging_root, destination, parent_fd=parent_fd)
            except BaseException as error:
                try:
                    _remove_verified_directory(name, parent_fd, expected, staging_fd)
                except (OSError, RecursionError) as cleanup_error:
                    note = f"Cannot remove staging directory '{staging_root}': {cleanup_error}"
                    if not hasattr(error, "add_note"):  # Python 3.10
                        raise error from ScafTransactionError(note)
                    error.add_note(note)
                raise
        finally:
            os.close(staging_fd)
    finally:
        os.close(parent_fd)
