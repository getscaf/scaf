"""Capture and apply project metadata without replacing the whole .scaf directory."""

from dataclasses import dataclass

import yaml

from .errors import ScafTransactionError, ScafUpdateConflictError, ScafValidationError
from .reconciliation import FileSnapshot
from .state_files import (
    ProjectState,
    deserialize_project_state,
    serialize_project_state,
)
from .transaction_fs import (
    Directory,
    Progress,
    describe,
    remove_scratch,
    require_kind,
    scratch_name,
)

_BASE_FILES = {"manifest.yml", "lock.yml", "state.json"}


@dataclass(frozen=True)
class StateSnapshot:
    files: dict[str, FileSnapshot]
    has_answers: bool
    state: ProjectState | None


def capture_live_state(metadata: Directory, previous: ProjectState) -> StateSnapshot:
    files = {}

    def read(name: str) -> str:
        with metadata.parent(name) as (parent, basename):
            if parent is None:
                raise ScafValidationError("Missing state ancestors.")
            files[name] = file = parent.require_file(basename)
            return file.content.decode("utf-8")

    try:
        has_answers = require_kind(metadata, "answers", is_directory=True) is not None
        if all(metadata.entry(name) is None for name in _BASE_FILES):
            with metadata.child("answers", missing_ok=True) as answers:
                if answers is not None and any(
                    name.endswith(".yml") for name in answers.names()
                ):
                    raise ScafValidationError(
                        "Answer files exist without the core state files."
                    )
            return StateSnapshot({}, has_answers, None)
        current = deserialize_project_state(read)
    except (ScafValidationError, OSError, UnicodeError, RecursionError):
        # State parser errors can contain raw YAML source text.
        raise ScafUpdateConflictError(
            "Cannot verify stored project state in .scaf; it is missing, unsafe, or invalid."
        ) from None
    if current != previous:
        raise ScafUpdateConflictError(
            "Stored project state in .scaf changed since planning."
        )
    return StateSnapshot(files, has_answers, current)


def candidate_state(result: ProjectState) -> StateSnapshot:
    try:
        files = {
            name: FileSnapshot(content, 0o600)
            for name, content in serialize_project_state(result).items()
        }
        parsed = _decode_state(files)
    except (
        ValueError,
        TypeError,
        ScafValidationError,
        RecursionError,
        KeyError,
        yaml.YAMLError,
    ):
        raise ScafTransactionError(
            "Cannot serialize valid candidate project state."
        ) from None
    return StateSnapshot(files, True, parsed)


def _decode_state(files: dict[str, FileSnapshot]) -> ProjectState:
    used = set()

    def read(name: str) -> str:
        used.add(name)
        return files[name].content.decode("utf-8")

    state = deserialize_project_state(read)
    if files.keys() != used:
        raise ScafValidationError("Unexpected snapshot files.")
    return state


def write_state_snapshot(directory: Directory, snapshot: StateSnapshot) -> None:
    if snapshot.has_answers:
        directory.mkdir("answers", 0o700)
    for name, data in snapshot.files.items():
        with directory.parent(name) as (parent, basename):
            parent.write(basename, data)
    if snapshot.has_answers:
        with directory.child("answers") as answers:
            answers.sync()
    directory.sync()


def read_state_snapshot(
    directory: Directory, *, expect_absent: bool = False
) -> StateSnapshot:
    try:
        files = {}
        with directory.child("answers", missing_ok=True) as answers:
            if answers is not None:
                for name in answers.names():
                    files[f"answers/{name}"] = answers.require_file(name)
            has_answers = answers is not None
        for name in directory.names():
            if name != "answers":
                if name not in _BASE_FILES:
                    raise ScafValidationError("Unexpected snapshot files.")
                files[name] = directory.require_file(name)
        if expect_absent:
            if files:
                raise ScafValidationError("Unexpected files for absent state.")
            return StateSnapshot(files, has_answers, None)
        return StateSnapshot(files, has_answers, _decode_state(files))
    except (ScafValidationError, OSError, ValueError, KeyError, RecursionError):
        raise ScafTransactionError(
            f"Invalid state snapshot {str(directory.path)!r}."
        ) from None


@dataclass(frozen=True)
class StateChanges:
    previous: StateSnapshot
    result: StateSnapshot
    identifier: str
    first_id: int

    def _paths(self, target: StateSnapshot | None = None) -> list[tuple[str, str]]:
        names = sorted(
            self.previous.files.keys() | self.result.files.keys(),
            key=lambda name: (name == "state.json", name),
        )
        paths = [
            (name, scratch_name(self.identifier, number))
            for number, name in enumerate(names, self.first_id)
        ]
        if target is not None:
            # Remove stale answers before writing new names, including
            # dependency renames that only change capitalization.
            paths.sort(key=lambda row: row[0] in target.files)
        return paths

    def validate_targets(self, metadata: Directory, progress: Progress | None) -> None:
        with describe("validate state rollback at", metadata.path):
            require_kind(metadata, "answers", is_directory=True)
            for name, scratch in self._paths():
                with metadata.parent(name) as (parent, basename):
                    if parent is not None:
                        require_kind(parent, basename)
                        if (
                            progress is None
                            or parent.path / scratch in progress.scratch
                        ):
                            require_kind(parent, scratch)

    def apply(self, metadata: Directory, progress: Progress) -> None:
        with describe("persist project state at", metadata.path):
            current = require_kind(metadata, "answers", is_directory=True)
            if (current is not None) != self.previous.has_answers:
                raise ScafTransactionError(
                    "Project state directory .scaf/answers changed since preparation."
                )
            if current is None:
                metadata.mkdir("answers", 0o700, progress)
            for name, scratch in self._paths(self.result):
                with metadata.parent(
                    name, check_case=name not in self.previous.files
                ) as (parent, basename):
                    if parent is None or parent.snapshot(
                        basename
                    ) != self.previous.files.get(name):
                        raise ScafTransactionError(
                            f"Stored state {name!r} changed since preparation."
                        )
                    candidate = self.result.files.get(name)
                    if candidate is None:
                        parent.unlink(basename, progress)
                    else:
                        parent.write(
                            basename, candidate, scratch=scratch, progress=progress
                        )

    def restore(self, metadata: Directory, progress: Progress | None) -> None:
        with describe("restore project state at", metadata.path):
            if (
                progress is None
                and self.previous.has_answers
                and metadata.entry("answers") is None
            ):
                metadata.mkdir("answers", 0o700)
            for name, scratch in self._paths(self.previous):
                previous = self.previous.files.get(name)
                with metadata.parent(name, check_case=previous is not None) as (
                    parent,
                    basename,
                ):
                    if parent is None:
                        continue
                    require_kind(parent, basename)
                    remove_scratch(parent, scratch, progress)
                    if (
                        progress is not None
                        and parent.path / basename not in progress.changed
                    ):
                        continue
                    if previous is not None:
                        parent.write(basename, previous, scratch=scratch)
                    elif basename in parent.names():
                        # lstat by itself also finds case aliases on APFS.
                        parent.unlink(basename)
                    else:
                        parent.sync()
            if not self.previous.has_answers and (
                progress is None or metadata.path / "answers" in progress.changed
            ):
                entry = require_kind(metadata, "answers", is_directory=True)
                if entry is not None:
                    metadata.rmdir("answers", entry, retain_nonempty=True)
                else:
                    metadata.sync()
