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
            shutil.rmtree(staging_root)
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            error.add_note(
                f"Cannot remove staging directory '{staging_root}': {cleanup_error}"
            )
        raise
