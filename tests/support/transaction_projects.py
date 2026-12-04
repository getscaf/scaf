import hashlib
import stat
from pathlib import Path

from scaf_cli.errors import ScafValidationError
from scaf_cli.journal import Journal, journal_name, read_journal
from scaf_cli.managed_paths import inspect_managed_path, normalized_file_mode
from scaf_cli.project_lock import require_project_lock
from scaf_cli.reconciliation import (
    DeleteOperation,
    FileSnapshot,
    ReconciliationPlan,
    WriteOperation,
)
from scaf_cli.state_files import (
    ManagedFileState,
    ProjectState,
    deserialize_project_state,
    write_project_state,
)


def load_project_state(project_root: Path) -> ProjectState:
    """Inspect test fixtures without taking a live lock or redacting codec errors."""

    def read(name: str) -> str:
        relative = f".scaf/{name}"
        try:
            facts = inspect_managed_path(project_root, relative)
            if facts.kind != "regular":
                raise ScafValidationError(
                    f"Expected a regular file, found {facts.kind}"
                )
            return facts.path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ScafValidationError) as error:
            raise ScafValidationError(
                f"Cannot read {project_root / relative}: {error}"
            ) from error

    return deserialize_project_state(read)


def load_prepared_journal(journal_root: Path, project_root: Path) -> Journal:
    """Read the prepared fixture's operations and state under the project lock."""
    project = require_project_lock(project_root)
    identifier, marker = journal_name(journal_root.name)
    assert marker == "prepared"
    assert journal_root.parent == project.metadata.path / "transactions"
    with (
        project.metadata.child("transactions") as transactions,
        transactions.child(journal_root.name) as directory,
    ):
        return read_journal(directory, identifier)


def managed(path, content, mode):
    mode = normalized_file_mode(mode)
    return ManagedFileState(
        path,
        "parent",
        (),
        hashlib.sha256(content).hexdigest(),
        mode,
        mode == 0o755,
        "text",
    )


def state(label, *files):
    return ProjectState(
        {
            "schema_version": 1,
            "parent": {"repo": "repo", "requested_ref": label},
            "dependencies": [],
            "classifications": {},
            "compose": {},
        },
        {
            "schema_version": 1,
            "parent": {
                "repo": "repo",
                "requested_ref": label,
                "selector_kind": "branch",
                "selected_ref": label,
                "commit": "a" * 40,
            },
            "children": {},
        },
        {"parent": {"value": f"private-{label}"}},
        files,
    )


def put(root, path, content, mode):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    target.chmod(mode)
    return target


def fixture_project(root):
    put(root, "existing/update", b"old bytes", 0o751)
    put(root, "old.txt", b"delete me", 0o640)
    previous = state(
        "old",
        managed("existing/update", b"old bytes", 0o751),
        managed("old.txt", b"delete me", 0o640),
    )
    write_project_state(root, previous)
    # A previous snapshot must restore precise contents/mode, not just values.
    answers = root / ".scaf/answers/parent.yml"
    answers.write_bytes(b"# original byte representation\nvalue: private-old\n")
    answers.chmod(0o640)
    result = state(
        "new",
        managed(".github/workflows/ci.yml", b"new bytes", 0o644),
        managed("existing/update", b"replacement", 0o644),
    )
    plan = ReconciliationPlan(
        (
            WriteOperation(
                ".github/workflows/ci.yml", FileSnapshot(b"new bytes", 0o644)
            ),
            WriteOperation("existing/update", FileSnapshot(b"replacement", 0o644)),
            DeleteOperation("old.txt"),
        ),
        result,
    )
    return previous, plan


def snapshot(root):
    return {
        file.relative_to(root).as_posix(): (
            file.read_bytes(),
            stat.S_IMODE(file.stat().st_mode),
        )
        for file in root.rglob("*")
        if file.is_file()
        and file.name != "scaf.lock"
        and ".scaf/transactions/" not in file.relative_to(root).as_posix()
    }
