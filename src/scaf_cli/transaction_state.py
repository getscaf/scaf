"""Capture and apply project metadata without replacing the whole .scaf directory."""

from dataclasses import asdict, dataclass
from subprocess import CalledProcessError

import yaml

from .atomic_fs import creation_mode
from .errors import ScafTransactionError, ScafUpdateConflictError, ScafValidationError
from .state_files import (
    ProjectState,
    deserialize_project_state,
    serialize_project_state,
    yaml_values_equal,
)
from .transaction_fs import (
    Directory,
    FileSnapshot,
    Progress,
    describe,
    restore_file,
    scratch_name,
)

_BASE_FILES = {"manifest.yml", "lock.yml", "state.json"}


@dataclass(frozen=True)
class StateSnapshot:
    files: dict[str, FileSnapshot]
    state: ProjectState


def capture_live_state(metadata: Directory, previous: ProjectState) -> StateSnapshot:
    files = {}

    def read(name: str) -> str:
        with metadata.parent(name) as (parent, basename):
            if parent is None:
                raise ScafValidationError("Missing state ancestors.")
            files[name] = file = parent.require_file(basename)
            return file.content.decode("utf-8")

    try:
        current = deserialize_project_state(read)
        equal = yaml_values_equal(
            tuple(asdict(row) for row in current.files),
            tuple(asdict(row) for row in previous.files),
        ) and all(
            yaml_values_equal(dict(left), dict(right))
            for left, right in (
                (current.manifest, previous.manifest),
                (current.lock, previous.lock),
                (current.answers, previous.answers),
            )
        )
    except (ScafValidationError, OSError, UnicodeError, RecursionError):
        # State parser errors can contain raw YAML source text.
        raise ScafUpdateConflictError(
            "Cannot verify stored project state in .scaf; it is missing, unsafe, or invalid."
        ) from None
    if not equal:
        raise ScafUpdateConflictError(
            "Stored project state in .scaf changed since planning."
        )
    return StateSnapshot(files, current)


def candidate_state(result: ProjectState, previous: StateSnapshot) -> StateSnapshot:
    try:
        serialized = serialize_project_state(result)
        new_mode = (
            creation_mode(0o666) if serialized.keys() - previous.files.keys() else 0
        )
        files = {
            name: FileSnapshot(
                content,
                previous.files[name].mode if name in previous.files else new_mode,
            )
            for name, content in serialized.items()
        }
        parsed = _decode_state(files)
    except (
        CalledProcessError,
        OSError,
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
    return StateSnapshot(files, parsed)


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
    directory.mkdir("answers", 0o700)
    for name, data in snapshot.files.items():
        with directory.parent(name) as (parent, basename):
            parent.write(basename, data)
    with directory.child("answers") as answers:
        answers.sync()
    directory.sync()


def read_state_snapshot(directory: Directory) -> StateSnapshot:
    try:
        files = {}
        with directory.child("answers") as answers:
            for name in answers.names():
                files[f"answers/{name}"] = answers.require_file(name)
        for name in directory.names():
            if name != "answers":
                if name not in _BASE_FILES:
                    raise ScafValidationError("Unexpected snapshot files.")
                files[name] = directory.require_file(name)
        return StateSnapshot(files, _decode_state(files))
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

    def _paths(self, target: StateSnapshot) -> list[tuple[str, str]]:
        names = sorted(
            self.previous.files.keys() | self.result.files.keys(),
            key=lambda name: (name == "state.json", name),
        )
        paths = [
            (name, scratch_name(self.identifier, number))
            for number, name in enumerate(names, self.first_id)
        ]
        # Remove stale answers before writing new names, including
        # dependency renames that only change capitalization.
        paths.sort(key=lambda row: row[0] in target.files)
        return paths

    def apply(self, metadata: Directory, progress: Progress) -> None:
        for name, scratch in self._paths(self.result):
            with describe("persist project state", metadata.path / name):
                with metadata.parent(
                    name, check_case=name not in self.previous.files
                ) as (parent, basename):
                    if parent is None:
                        raise ScafValidationError("Stored state ancestor is missing.")
                    previous = self.previous.files.get(name)
                    candidate = self.result.files.get(name)
                    if candidate is None:
                        parent.delete_file(
                            basename, previous, progress=progress, exact_name=True
                        )
                    elif candidate == previous:
                        progress.record_parent(parent, basename)
                        parent.expect_file(
                            basename, previous, exact_name=True, check_case=True
                        )
                    else:
                        parent.expect_file(basename, previous)
                        parent.write(
                            basename,
                            candidate,
                            scratch=scratch,
                            progress=progress,
                            before=previous,
                        )

    def verify_applied(self, metadata: Directory, progress: Progress) -> None:
        for name, _ in self._paths(self.result):
            with describe("verify persisted project state", metadata.path / name):
                with metadata.parent(name) as (parent, basename):
                    if parent is None:
                        raise ScafValidationError("Stored state ancestor is missing.")
                    progress.require_parent(parent, basename)
                    parent.expect_file(
                        basename, self.result.files.get(name), exact_name=True
                    )

    def restore(self, metadata: Directory, progress: Progress | None) -> None:
        prior_spellings = {name.casefold(): name for name in self.previous.files}
        for name, scratch in self._paths(self.previous):
            path = metadata.path / name
            if progress is not None and not progress.needs_restore(path, scratch):
                continue
            with describe("restore project state", path):
                with metadata.parent(name) as (parent, basename):
                    if parent is None:
                        raise ScafValidationError("Stored state ancestor is missing.")
                    # Candidate-only spellings are removed before restoring
                    # prior files. An already-restored prior spelling is not
                    # a conflict, but is never an alias for the unlink.
                    prior = prior_spellings.get(name.casefold())
                    restore_file(
                        parent,
                        basename,
                        self.previous.files.get(name),
                        self.result.files.get(name),
                        scratch,
                        progress,
                        exact_name=True,
                        alternate=prior.rsplit("/", 1)[-1] if prior else None,
                    )
