from json import JSONDecodeError
from pathlib import Path
from tempfile import TemporaryDirectory

from yaml.error import Mark

from .candidate import (
    AnswerInputs,
    CandidateRequest,
    build_compose_candidate,
    resolve_composition,
    resolve_dispatch,
)
from .errors import ScafValidationError
from .project_lock import project_lock, require_project_lock
from .reconciliation import plan_reconciliation
from .recovery import recover_transactions
from .sources import LockedSource, ResolutionWorkspace
from .state_files import ProjectState, deserialize_project_state
from .transactions import commit_transaction, prepare_transaction


def load_locked_project_state(project_root: Path) -> ProjectState:
    """Read and validate live state after recovery, without exposing its contents."""
    project = require_project_lock(project_root)
    metadata = project.metadata
    location = metadata.path

    def read(name: str) -> str:
        nonlocal location
        location = metadata.path / name
        with metadata.parent(name) as (parent, basename):
            file = parent.snapshot(basename) if parent is not None else None
            if file is None:
                raise FileNotFoundError
            return file.content.decode("utf-8")

    try:
        state = deserialize_project_state(read)
    except Exception as error:
        # YAML parser messages/marks may embed input, and even schema errors
        # can quote data. Only allow the exception type and numeric locations.
        detail = error
        while detail.__cause__ is not None:
            detail = detail.__cause__
        position = ""
        if isinstance(detail, JSONDecodeError):
            position = f":{detail.lineno}:{detail.colno}"
        else:
            for attribute in ("problem_mark", "context_mark"):
                mark = getattr(detail, attribute, None)
                if isinstance(mark, Mark):
                    position = f":{mark.line + 1}:{mark.column + 1}"
                    break
        raise ScafValidationError(
            f"{location}{position}: invalid project state ({type(detail).__name__})"
        ) from None

    requested = state.manifest["parent"]["requested_ref"]
    if requested != state.lock["parent"]["requested_ref"] or any(
        spec.get("ref") != state.lock["children"][spec["name"]]["requested_ref"]
        for spec in state.manifest.get("dependencies", [])
    ):
        raise ScafValidationError(
            f"{metadata.path}: requested refs in lock.yml do not match manifest.yml"
        )
    return state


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
            dispatch = resolve_dispatch(
                workspace,
                parent_request["repo"],
                effective_ref,
                project_root,
                fallback=None,
                locked=_locked_source(previous.lock["parent"], repo=None),
            )
            request = CandidateRequest(
                workspace,
                dispatch.source,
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
            plan = plan_reconciliation(previous, project_root, candidate)
            transaction = prepare_transaction(project_root, plan, previous)
            commit_transaction(transaction)
