from pathlib import Path
from tempfile import TemporaryDirectory

from .candidate import (
    AnswerInputs,
    CandidateRequest,
    ParentLocator,
    build_compose_candidate,
    resolve_compose_parent,
    resolve_composition,
)
from .project_lock import project_lock
from .reconciliation import plan_reconciliation
from .recovery import recover_transactions
from .sources import LockedSource, ResolutionWorkspace
from .state_files import load_locked_project_state
from .transactions import commit_transaction, prepare_transaction


def _locked_source(record: dict, *, repo: str | None) -> LockedSource:
    return LockedSource(
        repo=repo,
        requested_ref=record["requested_ref"],
        selector_kind=record["selector_kind"],
        selected_ref=record["selected_ref"],
        commit=record["commit"],
    )


def update_project(project_root: Path, vcs_ref: str | None) -> None:
    """Render and transactionally reconcile the full graph of a Compose project."""
    project_root = project_root.absolute()
    with project_lock(project_root):
        recover_transactions(project_root)
        previous = load_locked_project_state(project_root)
        parent_request = previous.manifest["parent"]
        effective_ref = parent_request["requested_ref"] if vcs_ref is None else vcs_ref
        with (
            TemporaryDirectory(prefix="scaf-update-") as scratch,
            ResolutionWorkspace(Path(scratch)) as workspace,
        ):
            parent = resolve_compose_parent(
                workspace,
                ParentLocator.parse(parent_request["repo"]),
                effective_ref,
                project_root,
                locked=_locked_source(previous.lock["parent"], repo=None),
            )
            request = CandidateRequest(
                workspace,
                parent,
                AnswerInputs(
                    previous.answers["parent"],
                    defaults=True,
                    interactive=False,
                    ignore_removed=True,
                    stored=True,
                    require_secret_defaults=True,
                ),
                folder_name=project_root.name,
            )
            analysis = resolve_composition(
                request,
                locked_children={
                    name: _locked_source(record, repo=record["repo"])
                    for name, record in previous.lock["children"].items()
                },
            )
            candidate = build_compose_candidate(analysis)
            plan = plan_reconciliation(
                previous, project_root, candidate.files, candidate.state
            )
            transaction = prepare_transaction(project_root, plan, previous)
            commit_transaction(transaction)
