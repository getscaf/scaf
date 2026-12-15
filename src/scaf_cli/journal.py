"""The versioned on-disk format for prepared update journals."""

import json
import os
import re
from dataclasses import dataclass
from functools import cached_property
from typing import Literal

from .errors import ScafTransactionError, ScafValidationError
from .paths import (
    SpellingTransitions,
    normalize_relative_path,
    path_key,
    path_prefixes,
    reserved_project_namespace,
)
from .reconciliation import matches_managed
from .state_files import is_integer
from .transaction_fs import Directory, FileSnapshot
from .transaction_state import (
    StateChanges,
    StateSnapshot,
    read_state_snapshot,
    write_state_snapshot,
)

_VERSION = 1
_METADATA = {"previous": "previous-state", "result": "result-state"}
_ENTRIES = {"operations.json", "backups", "candidates", *_METADATA.values()}


def journal_name(name: str) -> tuple[str, str]:
    match = re.fullmatch(
        r"\.([0-9a-f]+)\.(tmp)|([0-9a-f]+)\.(prepared|committed|aborted)", name
    )
    if match is None:
        raise ScafTransactionError(f"Unrecognized transaction journal name {name!r}.")
    return match.groups()[:2] if match[1] is not None else match.groups()[2:]


def managed_path(path: str) -> str:
    normalized = normalize_relative_path(path, "journal path")
    if normalized != path or reserved_project_namespace(path):
        raise ScafValidationError("Non-normalized or reserved managed path.")
    os.fsencode(path)
    return path


@dataclass(frozen=True)
class Operation:
    number: int
    kind: Literal["mkdir", "write", "delete", "rename-dir"]
    path: str
    backup: FileSnapshot | None = None
    candidate: FileSnapshot | None = None
    source: str | None = None
    directory_inode: tuple[int, int] | None = None
    delete_inode: tuple[int, int] | None = None

    def record(self) -> dict:
        fields = {
            "id": self.number,
            "kind": self.kind,
            "path": self.path,
            "existed": self.backup is not None,
        }
        if self.backup is not None:
            fields.update(backup=f"backups/{self.number}", backup_mode=self.backup.mode)
        if self.candidate is not None:
            fields.update(
                candidate=f"candidates/{self.number}",
                candidate_mode=self.candidate.mode,
            )
        if self.kind == "rename-dir":
            fields.update(
                source=self.source, directory_inode=list(self.directory_inode)
            )
        if self.delete_inode is not None:
            fields["delete_inode"] = list(self.delete_inode)
        return fields


@dataclass(frozen=True)
class Journal:
    identifier: str
    operations: tuple[Operation, ...]
    previous: StateSnapshot
    result: StateSnapshot

    @property
    def state_changes(self) -> StateChanges:
        return StateChanges(
            self.previous, self.result, self.identifier, len(self.operations)
        )

    @cached_property
    def transitions(self) -> SpellingTransitions:
        return SpellingTransitions.between(
            (row.path for row in self.previous.state.files),
            (row.path for row in self.result.state.files),
        )

    def validate_operations(self) -> None:
        all_paths = {}
        prefixes = {}
        new_ancestors = set()
        previous = {row.path: row for row in self.previous.state.files}
        result = {row.path: row for row in self.result.state.files}
        pairs = self.transitions.files.pairs
        directory_pairs = self.transitions.directories.pairs
        old_by_new = {new: old for old, new in pairs.items()}
        deletes = {op.path for op in self.operations if op.kind == "delete"}
        writes = {op.path: op for op in self.operations if op.kind == "write"}
        backed_write_ancestors = {
            path_key(prefix)
            for path, op in writes.items()
            if op.backup is not None
            for prefix in path_prefixes(path)
        }
        renames = {
            op.source: op.path for op in self.operations if op.kind == "rename-dir"
        }
        allowed = {
            old: new
            for old, new in pairs.items()
            if old in deletes and new in writes and writes[new].backup is None
        }
        allowed.update(self.transitions.directories.normalized_aliases)
        allowed.update(
            (old, new)
            for old, new in self.transitions.directories.case_renames.items()
            if renames.get(old) == new
        )

        def register(prefix: str) -> None:
            other = prefixes.setdefault(path_key(prefix), prefix)
            if (
                prefix != other
                and allowed.get(prefix) != other
                and allowed.get(other) != prefix
            ):
                raise ScafValidationError("Case-colliding operation paths.")

        for op in self.operations:
            for prefix in path_prefixes(managed_path(op.path)):
                register(prefix)
                if op.kind == "write" and op.backup is None:
                    new_ancestors.add(prefix)
            register(op.path)
            if op.path in all_paths:
                raise ScafValidationError("Duplicate project paths in journal.")
            all_paths[op.path] = op.kind
            if op.kind == "rename-dir":
                source = managed_path(op.source)
                if (
                    directory_pairs.get(source) != op.path
                    or source.rsplit("/", 1)[-1] == op.path.rsplit("/", 1)[-1]
                    or not any(path.startswith(op.path + "/") for path in writes)
                    # Rollback must empty the destination before reversing the move.
                    or path_key(op.path) in backed_write_ancestors
                    or op.directory_inode is None
                ):
                    raise ScafValidationError("Invalid directory spelling transition.")
                for prefix in (*path_prefixes(source), source):
                    register(prefix)
            if op.kind == "write" and (
                op.path not in result
                or not matches_managed(op.candidate, result[op.path])
            ):
                raise ScafValidationError(
                    "Journal candidate does not match result state."
                )
            if op.kind == "delete" and op.path in result:
                raise ScafValidationError("Journal deletion is still in result state.")
            if op.kind == "delete" and (op.delete_inode is not None) != (
                op.path in allowed
                or any(prefix in renames for prefix in path_prefixes(op.path))
            ):
                raise ScafValidationError("Invalid identity for journal deletion.")
            if op.kind in {"write", "delete"}:
                managed = previous.get(op.path)
                if (
                    op.kind == "write"
                    and (old := old_by_new.get(op.path)) not in deletes
                ):
                    managed = managed or previous.get(old)
                if (op.backup is None) != (managed is None) or (
                    managed is not None and not matches_managed(op.backup, managed)
                ):
                    raise ScafValidationError(
                        "Journal backup does not match prior state."
                    )
        for path, kind in all_paths.items():
            if kind == "mkdir" and path not in new_ancestors:
                raise ScafValidationError(
                    "Journal directory does not contain a new file."
                )
            parts = path.split("/")
            for end in range(1, len(parts)):
                ancestor = all_paths.get("/".join(parts[:end]))
                if ancestor is not None and ancestor not in {"mkdir", "rename-dir"}:
                    raise ScafValidationError("Journal file used as an ancestor.")
        if order_operations(self.operations) != self.operations:
            raise ScafValidationError("Unexpected project operation order.")


def order_operations(operations: tuple[Operation, ...]) -> tuple[Operation, ...]:
    writes = {path_key(op.path) for op in operations if op.kind == "write"}
    sources = {op.source for op in operations if op.kind == "rename-dir"}

    def priority(op):
        if op.kind == "delete" and (
            path_key(op.path) in writes
            or any(p in sources for p in path_prefixes(op.path))
        ):
            return 0, 0, op.path
        if op.kind == "rename-dir":
            return 1, op.path.count("/"), op.path
        if op.kind == "mkdir":
            return 2, op.path.count("/"), op.path
        return 3, 0, op.path

    return tuple(sorted(operations, key=priority))


def _created_entries(operations: tuple[Operation, ...]) -> list[dict[str, str]]:
    return [
        {"path": op.path, "kind": "directory" if op.kind == "mkdir" else "file"}
        for op in operations
        if op.backup is None and op.kind != "rename-dir"
    ]


def write_journal(directory: Directory, journal: Journal) -> None:
    for name in sorted(_ENTRIES - {"operations.json"}):
        directory.mkdir(name, 0o700)
    with (
        directory.child("backups") as backups,
        directory.child("candidates") as candidates,
    ):
        for op in journal.operations:
            if op.backup is not None:
                backups.write(str(op.number), FileSnapshot(op.backup.content, 0o600))
            if op.candidate is not None:
                candidates.write(
                    str(op.number), FileSnapshot(op.candidate.content, 0o600)
                )
        backups.sync()
        candidates.sync()
    for name, snapshot in (
        (_METADATA["previous"], journal.previous),
        (_METADATA["result"], journal.result),
    ):
        with directory.child(name) as destination:
            write_state_snapshot(destination, snapshot)
    data = {
        "schema_version": _VERSION,
        "transaction_id": journal.identifier,
        "operations": [op.record() for op in journal.operations],
        "created_entries": _created_entries(journal.operations),
        "metadata": _METADATA,
    }
    directory.write(
        "operations.json",
        FileSnapshot((json.dumps(data, indent=2) + "\n").encode("utf-8"), 0o600),
    )
    directory.sync()


def _no_duplicate_keys(entries):
    result = {}
    for name, value in entries:
        if name in result:
            raise ValueError("Duplicate key.")
        result[name] = value
    return result


def _read_blob(row: dict, number: int, key: str, directory: Directory) -> FileSnapshot:
    mode = row.get(f"{key}_mode")
    reference = f"{directory.path.name}/{number}"
    if row.get(key) != reference or not is_integer(mode) or not 0 <= mode <= 0o7777:
        raise ScafValidationError(f"Invalid {key} reference or mode.")
    return FileSnapshot(directory.require_file(str(number)).content, mode)


def _read_operations(
    rows: list, backups: Directory, candidates: Directory
) -> tuple[Operation, ...]:
    operations = []
    for number, row in enumerate(rows):
        if (
            not isinstance(row, dict)
            or not is_integer(row.get("id"))
            or row["id"] != number
        ):
            raise ScafValidationError("Invalid, duplicate, or unordered operation ID.")
        kind, existed = row.get("kind"), row.get("existed")
        if not isinstance(existed, bool) or not (
            (kind in ("mkdir", "rename-dir") and not existed)
            or (kind == "delete" and existed)
            or kind == "write"
        ):
            raise ScafValidationError("Invalid operation type or existence flag.")
        fields = {"id", "kind", "path", "existed"}
        if existed:
            fields.update(("backup", "backup_mode"))
        if kind == "write":
            fields.update(("candidate", "candidate_mode"))
        if kind == "rename-dir":
            fields.update(("source", "directory_inode"))
        if kind == "delete" and "delete_inode" in row:
            fields.add("delete_inode")
        if row.keys() != fields:
            raise ScafValidationError("Unexpected operation fields.")
        path = managed_path(row["path"])
        backup = _read_blob(row, number, "backup", backups) if existed else None
        candidate = (
            _read_blob(row, number, "candidate", candidates)
            if kind == "write"
            else None
        )
        source = inode = delete_inode = None
        if kind == "rename-dir":
            source = managed_path(row["source"])
            inode = _read_inode(row["directory_inode"])
        if "delete_inode" in fields:
            delete_inode = _read_inode(row["delete_inode"])
        operations.append(
            Operation(
                number, kind, path, backup, candidate, source, inode, delete_inode
            )
        )
    if set(backups.names()) != {
        str(op.number) for op in operations if op.backup is not None
    }:
        raise ScafValidationError("Unexpected backup entries.")
    if set(candidates.names()) != {
        str(op.number) for op in operations if op.candidate is not None
    }:
        raise ScafValidationError("Unexpected candidate entries.")
    return tuple(operations)


def _read_inode(value: object) -> tuple[int, int]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(is_integer(part) and part >= 0 for part in value)
    ):
        raise ScafValidationError("Invalid recorded path identity.")
    return tuple(value)


def read_journal(directory: Directory, identifier: str) -> Journal:
    try:
        data = json.loads(
            directory.require_file("operations.json").content.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
        )
        if (
            not isinstance(data, dict)
            or data.keys()
            != {
                "schema_version",
                "transaction_id",
                "operations",
                "created_entries",
                "metadata",
            }
            or not is_integer(data["schema_version"])
            or data["schema_version"] != _VERSION
            or data["transaction_id"] != identifier
            or data["metadata"] != _METADATA
            or not isinstance(data["operations"], list)
            or set(directory.names()) != _ENTRIES
        ):
            raise ScafValidationError("Invalid or unsupported journal schema.")
        with (
            directory.child("backups") as backups,
            directory.child("candidates") as candidates,
        ):
            operations = _read_operations(data["operations"], backups, candidates)
        if data["created_entries"] != _created_entries(operations):
            raise ScafValidationError("Invalid list of created project entries.")
        with (
            directory.child(_METADATA["previous"]) as previous_dir,
            directory.child(_METADATA["result"]) as result_dir,
        ):
            previous = read_state_snapshot(previous_dir)
            result = read_state_snapshot(result_dir)
        journal = Journal(identifier, operations, previous, result)
        journal.validate_operations()
        return journal
    except (OSError, ScafValidationError, ValueError, RecursionError):
        raise ScafTransactionError(
            f"Invalid prepared journal {str(directory.path)!r}: unsupported schema or damaged contents."
        ) from None
