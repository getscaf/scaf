"""The versioned on-disk format for prepared update journals."""

import json
import os
import re
from dataclasses import dataclass
from typing import Literal

from .errors import ScafTransactionError, ScafValidationError
from .paths import normalize_relative_path
from .reconciliation import FileSnapshot, matches_managed
from .state_files import _is_integer
from .transaction_fs import Directory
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
    if normalized != path or path.split("/", 1)[0].casefold() in {".git", ".scaf"}:
        raise ScafValidationError("Non-normalized or reserved managed path.")
    os.fsencode(path)
    return path


@dataclass(frozen=True)
class Operation:
    number: int
    kind: Literal["mkdir", "write", "delete"]
    path: str
    backup: FileSnapshot | None = None
    candidate: FileSnapshot | None = None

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

    def validate_operations(self) -> None:
        all_paths = {}
        prefixes = {}
        new_ancestors = set()
        previous = (
            {row.path: row for row in self.previous.state.files}
            if self.previous.state is not None
            else None
        )
        result = {row.path: row for row in self.result.state.files}
        for op in self.operations:
            parts = managed_path(op.path).split("/")
            for end in range(1, len(parts) + 1):
                prefix = "/".join(parts[:end])
                if prefix != prefixes.setdefault(prefix.casefold(), prefix):
                    raise ScafValidationError("Case-colliding operation paths.")
                if end < len(parts) and op.kind == "write" and op.backup is None:
                    new_ancestors.add(prefix)
            if op.path in all_paths:
                raise ScafValidationError("Duplicate project paths in journal.")
            all_paths[op.path] = op.kind
            if op.kind == "write" and (
                op.path not in result
                or not matches_managed(op.candidate, result[op.path])
            ):
                raise ScafValidationError(
                    "Journal candidate does not match result state."
                )
            if op.kind == "delete" and op.path in result:
                raise ScafValidationError("Journal deletion is still in result state.")
            if op.kind != "mkdir" and previous is not None:
                managed = previous.get(op.path)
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
                if ancestor is not None and ancestor != "mkdir":
                    raise ScafValidationError("Journal file used as an ancestor.")
        if _ordered(self.operations) != self.operations:
            raise ScafValidationError("Unexpected project operation order.")


def _ordered(operations: tuple[Operation, ...]) -> tuple[Operation, ...]:
    return tuple(
        sorted(
            operations,
            key=lambda op: (
                op.kind != "mkdir",
                op.path.count("/") if op.kind == "mkdir" else 0,
                op.path,
            ),
        )
    )


def _created_entries(operations: tuple[Operation, ...]) -> list[dict[str, str]]:
    return [
        {"path": op.path, "kind": "directory" if op.kind == "mkdir" else "file"}
        for op in operations
        if op.backup is None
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
    metadata = dict(_METADATA)
    if journal.previous.state is None:
        metadata["previous_state_absent"] = True
    data = {
        "schema_version": _VERSION,
        "transaction_id": journal.identifier,
        "operations": [op.record() for op in journal.operations],
        "created_entries": _created_entries(journal.operations),
        "metadata": metadata,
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
    if row.get(key) != reference or not _is_integer(mode) or not 0 <= mode <= 0o7777:
        raise ScafValidationError(f"Invalid {key} reference or mode.")
    return FileSnapshot(directory.require_file(str(number)).content, mode)


def _read_operations(
    rows: list, backups: Directory, candidates: Directory
) -> tuple[Operation, ...]:
    operations = []
    for number, row in enumerate(rows):
        if (
            not isinstance(row, dict)
            or not _is_integer(row.get("id"))
            or row["id"] != number
        ):
            raise ScafValidationError("Invalid, duplicate, or unordered operation ID.")
        kind, existed = row.get("kind"), row.get("existed")
        if not isinstance(existed, bool) or not (
            (kind == "mkdir" and not existed)
            or (kind == "delete" and existed)
            or kind == "write"
        ):
            raise ScafValidationError("Invalid operation type or existence flag.")
        fields = {"id", "kind", "path", "existed"}
        if existed:
            fields.update(("backup", "backup_mode"))
        if kind == "write":
            fields.update(("candidate", "candidate_mode"))
        if row.keys() != fields:
            raise ScafValidationError("Unexpected operation fields.")
        path = managed_path(row["path"])
        backup = _read_blob(row, number, "backup", backups) if existed else None
        candidate = (
            _read_blob(row, number, "candidate", candidates)
            if kind == "write"
            else None
        )
        operations.append(Operation(number, kind, path, backup, candidate))
    if set(backups.names()) != {
        str(op.number) for op in operations if op.backup is not None
    }:
        raise ScafValidationError("Unexpected backup entries.")
    if set(candidates.names()) != {
        str(op.number) for op in operations if op.candidate is not None
    }:
        raise ScafValidationError("Unexpected candidate entries.")
    return tuple(operations)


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
            or not _is_integer(data["schema_version"])
            or data["schema_version"] != _VERSION
            or data["transaction_id"] != identifier
            or not isinstance(data["metadata"], dict)
            or not isinstance(data["operations"], list)
            or set(directory.names()) != _ENTRIES
        ):
            raise ScafValidationError("Invalid or unsupported journal schema.")
        metadata = data["metadata"]
        absent = "previous_state_absent" in metadata
        if (
            absent and metadata.pop("previous_state_absent") is not True
        ) or metadata != _METADATA:
            raise ScafValidationError("Invalid journal metadata fields.")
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
            previous = read_state_snapshot(previous_dir, expect_absent=absent)
            result = read_state_snapshot(result_dir)
        journal = Journal(identifier, operations, previous, result)
        journal.validate_operations()
        return journal
    except (OSError, ScafValidationError, ValueError, RecursionError):
        raise ScafTransactionError(
            f"Invalid prepared journal {str(directory.path)!r}: unsupported schema or damaged contents."
        ) from None
