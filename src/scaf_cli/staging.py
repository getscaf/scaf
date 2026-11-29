import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from .atomic_fs import rename_directory_noreplace
from .errors import ScafTransactionError, ScafValidationError
from .inventory import FileRecord
from .managed_paths import require_safe_ancestors
from .state_files import ProjectState, managed_state_path, write_project_state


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


def _restore_directory_access(path: Path | str, dir_fd: int | None = None) -> None:
    if not stat.S_ISDIR(os.lstat(path, dir_fd=dir_fd).st_mode):
        return
    # Open relative to the verified parent and chmod the descriptor, so a
    # symlink swapped in after lstat cannot redirect the permission change.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        directory = os.fstat(fd)
        mode = stat.S_IMODE(directory.st_mode)
        writable = mode | stat.S_IWUSR | stat.S_IXUSR
        if writable != mode and directory.st_uid == os.geteuid():
            os.fchmod(fd, writable)
        for name in os.listdir(fd):
            _restore_directory_access(name, fd)
    finally:
        os.close(fd)


def _remove_staging(staging_root: Path) -> None:
    try:
        shutil.rmtree(staging_root)
    except OSError:
        _restore_directory_access(staging_root)
        shutil.rmtree(staging_root)


def stage_create(destination: Path, render: Callable[[Path], None]) -> None:
    """Give the caller an isolated sibling to build and finalize before commit."""
    if "\x00" in str(destination):
        raise ScafValidationError(f"Destination {str(destination)!r} contains NUL.")
    destination = destination.absolute()
    if os.path.lexists(destination):
        raise ScafValidationError(f"Destination '{destination}' already exists.")
    if not destination.parent.is_dir():
        raise ScafValidationError(
            f"Destination parent '{destination.parent}' is not a directory."
        )

    staging_root = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.scaf-", dir=destination.parent)
    )
    try:
        render(staging_root)
        commit_create(staging_root, destination)
    except BaseException as error:
        try:
            _remove_staging(staging_root)
        except (OSError, RecursionError) as cleanup_error:
            if not (
                isinstance(cleanup_error, FileNotFoundError)
                and cleanup_error.filename == str(staging_root)
            ):
                note = (
                    f"Cannot remove staging directory '{staging_root}': {cleanup_error}"
                )
                if not hasattr(error, "add_note"):  # Python 3.10
                    raise error from ScafTransactionError(note)
                error.add_note(note)
        raise
