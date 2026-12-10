import stat
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from pathlib import Path
from typing import Literal

from .errors import ScafTemplateError, ScafValidationError
from .managed_paths import PathFacts, inspect_managed_path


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


def collect_files(root: Path) -> dict[str, FileRecord]:
    """Inventory a render root; only regular leaf files can become records."""
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ScafValidationError(f"Invalid render root '{root}': expected directory.")
    pending = [entry.name for entry in root.iterdir()]
    heapify(pending)
    leaves: dict[str, PathFacts] = {}
    while pending:
        path = heappop(pending)
        facts = inspect_managed_path(root, path)
        if facts.kind == "directory":
            for entry in facts.path.iterdir():
                heappush(pending, entry.relative_to(root).as_posix())
        elif facts.kind == "regular":
            leaves[path] = facts
        else:
            raise ScafValidationError(f"Invalid rendered path '{path}': {facts.kind}.")

    records: dict[str, FileRecord] = {}
    for path, facts in leaves.items():
        assert facts.mode is not None
        content = facts.path.read_bytes()
        kind: Literal["text", "binary"] = "text"
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            kind = "binary"
        records[path] = FileRecord(path, content, facts.mode, kind)
    return records
