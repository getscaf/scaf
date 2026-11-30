import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import ScafValidationError
from .paths import normalize_relative_path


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
