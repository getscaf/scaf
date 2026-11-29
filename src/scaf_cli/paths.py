from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache

from .errors import ScafValidationError


def normalize_relative_path(raw: str, field: str) -> str:
    if not isinstance(raw, str) or not raw or raw.startswith("/") or "\\" in raw:
        raise ScafValidationError(f"Invalid {field}: {raw!r}")
    parts = raw.split("/")
    if any(part in {"", ".."} for part in parts):
        raise ScafValidationError(f"Invalid {field}: {raw!r}")
    normalized = "/".join(part for part in parts if part != ".")
    if not normalized:
        raise ScafValidationError(f"Invalid {field}: {raw!r}")
    return normalized


@dataclass(frozen=True)
class RootGlob:
    raw: str
    parts: tuple[str, ...]

    @classmethod
    def parse(cls, raw: str, field: str) -> "RootGlob":
        normalized = normalize_relative_path(raw, field)
        return cls(raw=normalized, parts=tuple(normalized.split("/")))

    def matches(self, path: str) -> bool:
        path_parts = tuple(normalize_relative_path(path, "rendered path").split("/"))

        @lru_cache(maxsize=None)
        def match(pattern_index: int, path_index: int) -> bool:
            if pattern_index == len(self.parts):
                return path_index == len(path_parts)
            pattern = self.parts[pattern_index]
            if pattern == "**":
                return match(pattern_index + 1, path_index) or (
                    path_index < len(path_parts)
                    and match(pattern_index, path_index + 1)
                )
            return (
                path_index < len(path_parts)
                and fnmatchcase(path_parts[path_index], pattern)
                and match(pattern_index + 1, path_index + 1)
            )

        return match(0, 0)
