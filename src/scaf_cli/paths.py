import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

from .errors import ScafValidationError


def same_spelling(left: str, right: str) -> bool:
    """Compare exact spellings, ignoring only Unicode normalization."""
    return unicodedata.normalize("NFC", left) == unicodedata.normalize("NFC", right)


def path_key(name: str) -> str:
    """Compare canonically equivalent spellings without changing output names."""
    return unicodedata.normalize("NFC", name).casefold()


def path_prefixes(path: str) -> Iterator[str]:
    parts = path.split("/")
    return ("/".join(parts[:end]) for end in range(1, len(parts)))


@dataclass(frozen=True)
class SpellingChanges:
    case_renames: dict[str, str] = field(default_factory=dict)
    normalized_aliases: dict[str, str] = field(default_factory=dict)

    @property
    def pairs(self) -> dict[str, str]:
        return self.case_renames | self.normalized_aliases


def spelling_pairs(
    previous: Iterable[str], result: Iterable[str], *, leaf_only: bool = False
) -> SpellingChanges:
    """Pair unambiguous spellings of one key, classifying directory changes by leaf."""

    def unique(paths: Iterable[str]) -> dict[str, str]:
        groups: dict[str, set[str]] = {}
        for path in paths:
            groups.setdefault(path_key(path), set()).add(path)
        return {
            key: next(iter(names)) for key, names in groups.items() if len(names) == 1
        }

    old = unique(previous)
    changes = SpellingChanges()
    for key, path in unique(result).items():
        source = old.get(key)
        if source is None or source == path:
            continue
        left, right = (
            (Path(source).name, Path(path).name) if leaf_only else (source, path)
        )
        if same_spelling(left, right):
            changes.normalized_aliases[source] = path
        else:
            changes.case_renames[source] = path
    return changes


@dataclass(frozen=True)
class NameTransition:
    kind: Literal["normalization", "case"]
    alternate: str


@dataclass(frozen=True)
class SpellingTransitions:
    files: SpellingChanges = field(default_factory=SpellingChanges)
    directories: SpellingChanges = field(default_factory=SpellingChanges)
    names: dict[Path, NameTransition] = field(default_factory=dict)

    @classmethod
    def between(
        cls, previous: Iterable[str], result: Iterable[str]
    ) -> "SpellingTransitions":
        previous, result = tuple(previous), tuple(result)
        files = spelling_pairs(previous, result)
        directories = spelling_pairs(
            {prefix for path in previous for prefix in path_prefixes(path)},
            {prefix for path in result for prefix in path_prefixes(path)},
            leaf_only=True,
        )
        names = {}
        for old, new in (directories.pairs | files.pairs).items():
            left, right = Path(old), Path(new)
            kind = "normalization" if same_spelling(left.name, right.name) else "case"
            names[left] = NameTransition(kind, right.name)
            names[right] = NameTransition(kind, left.name)
        return cls(files, directories, names)


def normalize_relative_path(raw: str, field: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or raw.startswith("/")
        or "\\" in raw
        or "\x00" in raw
    ):
        raise ScafValidationError(f"Invalid {field}: {raw!r}")
    parts = raw.split("/")
    if any(part in {"", ".."} for part in parts):
        raise ScafValidationError(f"Invalid {field}: {raw!r}")
    normalized = "/".join(part for part in parts if part != ".")
    if not normalized:
        raise ScafValidationError(f"Invalid {field}: {raw!r}")
    return normalized


def reserved_project_namespace(path: str) -> str | None:
    """Return the reserved root component of a normalized managed path."""
    namespace = path_key(path.split("/", 1)[0])
    return namespace if namespace in {".git", ".scaf"} else None


def case_alias_groups(paths: Iterable[str]) -> Iterator[dict[str, list[str]]]:
    """Group affected normalized paths by spelling at each aliased component."""
    siblings: dict[tuple[str, ...], dict[str, list[str]]] = {}
    for path in sorted(paths):
        prefix = ()
        for name in path.split("/"):
            prefix += (path_key(name),)
            siblings.setdefault(prefix, {}).setdefault(name, []).append(path)
    yield from (spellings for spellings in siblings.values() if len(spellings) > 1)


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

        pending = [(0, 0)]
        visited = set()
        while pending:
            pattern_index, path_index = state = pending.pop()
            if state in visited:
                continue
            visited.add(state)

            if pattern_index == len(self.parts):
                if path_index == len(path_parts):
                    return True
                continue

            pattern = self.parts[pattern_index]
            if pattern == "**":
                if path_index < len(path_parts):
                    pending.append((pattern_index, path_index + 1))
                pending.append((pattern_index + 1, path_index))
            elif path_index < len(path_parts) and fnmatchcase(
                path_parts[path_index], pattern
            ):
                pending.append((pattern_index + 1, path_index + 1))

        return False
