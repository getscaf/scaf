import os
import secrets
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from subprocess import CalledProcessError

from .atomic_fs import creation_mode, rename_directory_noreplace
from .errors import ScafTransactionError, ScafValidationError
from .inventory import FileRecord
from .managed_paths import (
    DIRECTORY_FLAGS,
    PARENT_FLAGS,
    remove_verified_directory,
    require_safe_ancestors,
    require_same_directory,
    rmdir_verified,
)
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
    # Ignore transient metadata without including this file in update state.
    with (staging_root / ".scaf/.gitignore").open("xb") as output:
        output.write(b"/scaf.lock\n/transactions/\n")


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


@contextmanager
def _open_destination_parent(path: Path) -> Iterator[tuple[Path, int]]:
    with ExitStack() as opened:
        try:
            missing = []
            ancestor = path
            while True:
                try:
                    parent = ancestor.resolve(strict=True)
                    break
                except FileNotFoundError:
                    if ancestor == ancestor.parent or os.path.lexists(ancestor):
                        raise
                    missing.append(ancestor.name)
                    ancestor = ancestor.parent

            # Honor existing directory aliases, then create missing components
            # relative to the pinned ancestor without traversing new symlinks.
            expected = parent.lstat()
            fd = os.open(parent, PARENT_FLAGS)
            opened.callback(os.close, fd)
            require_same_directory(expected, os.fstat(fd), str(parent))
            for name in reversed(missing):
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    pass
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                fd = os.open(name, PARENT_FLAGS, dir_fd=fd)
                opened.callback(os.close, fd)
                require_same_directory(entry, os.fstat(fd), name)
                parent /= name
            if missing:
                parent = parent.resolve(strict=True)
                require_same_directory(parent.lstat(), os.fstat(fd), str(parent))
        except (OSError, RuntimeError) as error:
            raise ScafValidationError(
                f"Cannot open or create destination parent '{path}': {error}"
            ) from error
        yield parent, fd


def stage_create(destination: Path, render: Callable[[Path], None]) -> None:
    """Give the caller an isolated sibling to build and finalize before commit."""
    if "\x00" in str(destination):
        raise ScafValidationError(f"Destination {str(destination)!r} contains NUL.")
    destination = destination.absolute()
    if os.path.lexists(destination):
        raise ScafValidationError(f"Destination '{destination}' already exists.")

    with _open_destination_parent(destination.parent) as (parent, parent_fd):
        if _entry_exists(destination.name, parent_fd):
            raise ScafValidationError(f"Destination '{destination}' already exists.")
        expected = staging_fd = None
        ready = False
        try:
            try:
                while True:
                    name = f".{destination.name}.scaf-{secrets.token_urlsafe(6)}"
                    staging_root = parent / name
                    try:
                        os.mkdir(name, 0o700, dir_fd=parent_fd)
                    except FileExistsError:
                        continue
                    break
                # A same-user race between mkdir and this stat is out of scope.
                expected = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                staging_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=parent_fd)
                # Keep the verified inode alive throughout rendering and cleanup.
                require_same_directory(expected, os.fstat(staging_fd), name)
            except OSError as error:
                raise ScafTransactionError(
                    f"Cannot allocate staging directory '{staging_root}' for '{destination}': {error}"
                ) from error
            ready = True
            render(staging_root)
            try:
                mode = creation_mode(0o777)
                _verify_render_paths(staging_root, destination, parent_fd, expected)
                os.fchmod(staging_fd, mode)
            except (OSError, CalledProcessError, ValueError):
                raise ScafTransactionError(
                    f"Cannot set permissions on staged project {str(staging_root)!r}."
                ) from None
            commit_create(staging_root, destination, parent_fd=parent_fd)
        except BaseException as error:
            if expected is not None:
                try:
                    if ready:
                        remove_verified_directory(name, parent_fd, expected, staging_fd)
                    else:
                        # Nothing was rendered; remove only the verified empty entry.
                        rmdir_verified(name, parent_fd, expected)
                except (OSError, RecursionError) as cleanup_error:
                    note = f"Cannot remove staging directory '{staging_root}': {cleanup_error}"
                    if not hasattr(error, "add_note"):  # Python 3.10
                        raise error from ScafTransactionError(note)
                    error.add_note(note)
            raise
        finally:
            if staging_fd is not None:
                os.close(staging_fd)
