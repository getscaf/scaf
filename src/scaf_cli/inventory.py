import os
import stat
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from pathlib import Path
from typing import Literal

from .errors import ScafConflictError, ScafTemplateError, ScafValidationError
from .managed_paths import PathFacts, inspect_managed_path
from .paths import path_prefixes


@dataclass(frozen=True)
class FileRecord:
    path: str
    content: bytes
    mode: int
    kind: Literal["text", "binary"]

    @property
    def text(self) -> str:
        if self.kind == "binary":
            raise ScafTemplateError(f"Binary file '{self.path}' is not text context.")
        return self.content.decode("utf-8")


def _verify_rendered_lookup(root: Path, logical: str, listed: PathFacts) -> None:
    try:
        named = inspect_managed_path(root, logical)
        if named.kind == listed.kind and os.path.samestat(
            named.path.lstat(), listed.path.lstat()
        ):
            return
    except (ScafValidationError, OSError):
        pass
    # The spelling may contain interpolated answers; do not include it here.
    raise ScafValidationError(
        "Render scratch lookup does not identify the listed entry."
    )


def collect_files(
    root: Path, rendered_paths: Iterable[str] = ()
) -> dict[str, FileRecord]:
    """Read physical scratch entries while retaining their logical rendered spellings."""
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ScafValidationError(f"Invalid render root '{root}': expected directory.")
    spellings = {
        unicodedata.normalize("NFC", prefix): prefix
        for path in rendered_paths
        for prefix in (*path_prefixes(path), path)
    }
    pending = [(entry.name, entry.name) for entry in root.iterdir()]
    heapify(pending)
    leaves: dict[str, PathFacts] = {}
    while pending:
        path, fallback = heappop(pending)
        facts = inspect_managed_path(root, path)
        if facts.kind not in {"directory", "regular"}:
            raise ScafValidationError(f"Invalid rendered path '{path}': {facts.kind}.")
        logical = spellings.get(unicodedata.normalize("NFC", path), fallback)
        if logical != path:
            _verify_rendered_lookup(root, logical, facts)
        if facts.kind == "directory":
            for entry in facts.path.iterdir():
                heappush(pending, (f"{path}/{entry.name}", f"{logical}/{entry.name}"))
        elif logical in leaves:
            raise ScafConflictError(
                "Distinct render scratch entries match one logical path."
            )
        else:
            leaves[logical] = facts

    records: dict[str, FileRecord] = {}
    for path, facts in sorted(leaves.items()):
        assert facts.mode is not None
        content = facts.path.read_bytes()
        kind: Literal["text", "binary"] = "text"
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            kind = "binary"
        records[path] = FileRecord(path, content, facts.mode, kind)
    return records
