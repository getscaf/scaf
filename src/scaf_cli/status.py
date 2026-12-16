"""Inspect stored Compose state without resolving or rendering templates."""

from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from .errors import ScafValidationError
from .project_lock import project_lock, require_project_lock
from .reconciliation import matches_managed, read_snapshot
from .recovery import recover_transactions
from .reports import StatusReport
from .state_files import load_locked_project_state
from .transaction_fs import PathInspection, PathSiblingError, PathSpellingError


def _source_summary(lock: Mapping[str, str]) -> dict[str, str]:
    return {key: lock[key] for key in ("repo", "selected_ref", "commit")}


def status_project(project_root: Path) -> StatusReport:
    """Recover any interrupted update and report the current local project."""
    project_root = project_root.absolute()
    with project_lock(project_root):
        recover_transactions(project_root)
        project = require_project_lock(project_root)
        state = load_locked_project_state(project_root)
        dependencies = state.manifest.get("dependencies", [])
        children = state.lock["children"]
        local_changes = []
        inspection = PathInspection()
        for managed in state.files:  # Loaded in path order.
            try:
                current = read_snapshot(
                    project_root,
                    managed.path,
                    inspection=inspection,
                    root_fd=project.root.fd,
                )
            except PathSiblingError as error:
                change = f"ambiguous with unmanaged sibling {error.sibling!r}"
            except PathSpellingError:
                change = "modified locally"
            except (ScafValidationError, OSError):
                change = "unsafe or unreadable local path"
            else:
                if current is None:
                    change = "deleted locally"
                elif not matches_managed(current, managed):
                    change = "modified locally"
                else:
                    continue
            local_changes.append(f"{managed.path!r}: {change}")

        classifications = state.manifest["classifications"].values()
        report = StatusReport(
            parent=_source_summary(state.lock["parent"]),
            children=tuple(
                {"name": child["name"], **_source_summary(children[child["name"]])}
                for child in dependencies
            ),
            owner_counts=dict(Counter(managed.owner for managed in state.files)),
            excluded_count=sum(len(child["excluded"]) for child in classifications),
            suppressed_count=sum(len(child["suppressed"]) for child in classifications),
            local_changes=tuple(local_changes),
        )
        project.validate()
        return report
