import ctypes
import errno
import os
import subprocess
import sys
from pathlib import Path

from .errors import ScafTransactionError

_AT_FDCWD = -100  # Linux
_RENAME_NOREPLACE = 1  # Linux
_RENAME_EXCL = 4  # macOS
_UNSUPPORTED = {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}


def creation_mode(mode: int) -> int:
    # POSIX only exposes umask via a setter. Read it in a child so no other
    # thread can create a file while the parent process's mask is cleared.
    mask = subprocess.check_output(  # nosec B603
        [sys.executable, "-I", "-S", "-c", "import os; print(os.umask(0))"]
    )
    return mode & ~int(mask)


def rename_directory_noreplace(
    source: Path,
    destination: Path,
    *,
    parent_fd: int | None = None,
    require_descriptor: bool = False,
) -> None:
    """Commit a directory without replacing even an empty destination.

    With a shared parent fd, only the basenames are used. The source path
    must name the resolved parent for the macOS path-only exclusive primitive,
    which a managed-path transaction can disallow.
    """
    unsupported = (
        f"Destination filesystem does not support exclusive directory rename for '{destination}'. "
        "Select a local filesystem that supports no-replace rename."
    )
    if sys.platform not in {"linux", "darwin"} or (
        require_descriptor and parent_fd is None
    ):
        raise ScafTransactionError(unsupported)

    src, dst = os.fsencode(source), os.fsencode(destination)
    if b"\x00" in src or b"\x00" in dst:
        raise ScafTransactionError(
            f"Cannot rename {str(source)!r} to {str(destination)!r}: path contains NUL."
        )

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "linux":
            rename_at = libc.renameat2
        elif parent_fd is not None:
            rename_at = getattr(libc, "renameatx_np", None)
        else:
            rename_at = None

        if rename_at is not None:
            rename = rename_at
            rename.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            fd = _AT_FDCWD if parent_fd is None else parent_fd
            if parent_fd is not None:
                src, dst = os.fsencode(source.name), os.fsencode(destination.name)
            flag = _RENAME_NOREPLACE if sys.platform == "linux" else _RENAME_EXCL
            args = (fd, src, fd, dst, flag)
        elif require_descriptor:
            raise ScafTransactionError(unsupported)
        else:
            if parent_fd is not None:
                dst = os.fsencode(source.with_name(destination.name))
            rename = libc.renamex_np
            rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            args = (src, dst, _RENAME_EXCL)
    except (AttributeError, OSError) as error:
        raise ScafTransactionError(unsupported) from error

    rename.restype = ctypes.c_int
    if rename(*args) == 0:
        return
    code = ctypes.get_errno()
    if code in _UNSUPPORTED:
        raise ScafTransactionError(unsupported)
    detail = (
        "destination already exists"
        if code in {errno.EEXIST, errno.ENOTEMPTY}
        else os.strerror(code)
    )
    raise ScafTransactionError(
        f"Cannot rename '{source}' to '{destination}': {detail}."
    )
