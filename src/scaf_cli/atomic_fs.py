import ctypes
import errno
import os
import sys
from pathlib import Path

from .errors import ScafTransactionError

_AT_FDCWD = -100  # Linux
_RENAME_NOREPLACE = 1  # Linux
_RENAME_EXCL = 4  # macOS
_UNSUPPORTED = {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}


def rename_directory_noreplace(source: Path, destination: Path) -> None:
    """Commit a staged directory without replacing even an empty destination."""
    unsupported = (
        f"Destination filesystem does not support exclusive directory rename for '{destination}'. "
        "Select a local filesystem that supports no-replace rename."
    )
    if sys.platform not in {"linux", "darwin"}:
        raise ScafTransactionError(unsupported)

    src, dst = os.fsencode(source), os.fsencode(destination)
    if b"\x00" in src or b"\x00" in dst:
        raise ScafTransactionError(
            f"Cannot rename {str(source)!r} to {str(destination)!r}: path contains NUL."
        )

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "linux":
            rename = libc.renameat2
            rename.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            args = (_AT_FDCWD, src, _AT_FDCWD, dst, _RENAME_NOREPLACE)
        else:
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
