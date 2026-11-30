import os
import stat
import sysconfig
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from copier import Worker

from . import parent_tasks, staging
from .answer_values import exact_values_equal
from .candidate import (
    AnswerInputs,
    CandidateRequest,
    FallbackRequest,
    SingleTemplate,
    build_compose_candidate,
    resolve_composition,
    resolve_dispatch,
)
from .copier_compat import Copier81Compatibility
from .errors import ScafAnswerError, ScafTemplateError, ScafValidationError
from .manifest import ManifestLoader, check_yaml_cycles, yaml_error_position
from .sources import ResolutionWorkspace, ResolvedSource


@dataclass(frozen=True)
class CreateOptions:
    parent_repo: str
    destination: Path
    vcs_ref: str | None
    answers_file: Path | None
    defaults: bool
    injected_answers: Mapping[str, object]


def load_create_answers(
    path: Path | None, injected: Mapping[str, object]
) -> dict[str, object]:
    data = {}
    if path is not None:
        try:
            text = path.read_text(encoding="utf-8")
            loaded = yaml.load(text, Loader=ManifestLoader)  # nosec B506
            check_yaml_cycles(loaded, set(), set())
        except Exception as error:
            # Parser diagnostics (including mark/problem text) may quote input.
            location = f"{path}{yaml_error_position(error)}"
            raise ScafAnswerError(
                f"{location}: invalid answers file ({type(error).__name__})"
            ) from None
        if loaded is not None:
            if not isinstance(loaded, dict) or not all(
                isinstance(key, str) for key in loaded
            ):
                raise ScafAnswerError(
                    f"Answers file '{path}' must contain a mapping with string keys."
                )
            data = loaded
    return _merge_create_answers(data, injected)


def _merge_create_answers(
    data: dict[str, object], injected: Mapping[str, object]
) -> dict[str, object]:
    for key, value in injected.items():
        if key in data and not exact_values_equal(data[key], value):
            raise ScafAnswerError(
                f"Answer {key!r} differs between the answers file and injected data; supply it once or make the values match."
            )
        data[key] = value
    return data


def _snapshot_metadata(staging_root: Path) -> dict[str, tuple[int, bytes | None]]:
    root = staging_root / ".scaf"
    pending = [root]
    snapshot = {}
    try:
        while pending:
            path = pending.pop()
            mode = path.lstat().st_mode
            key = path.relative_to(staging_root).as_posix()
            if stat.S_ISDIR(mode):
                snapshot[key] = (mode, None)
                pending.extend(path.iterdir())
            elif stat.S_ISREG(mode):
                snapshot[key] = (mode, path.read_bytes())
            else:
                raise ScafTemplateError(
                    f"Unexpected entry in staged .scaf/ metadata: {key!r}."
                )
    except OSError as error:
        raise ScafTemplateError(
            f"Cannot verify staged .scaf/ metadata: {error}"
        ) from error
    return snapshot


def _copy_single(dispatch: SingleTemplate | Worker, fallback: FallbackRequest) -> None:
    adapter = Copier81Compatibility()
    with adapter.task_path(sysconfig.get_path("scripts")), adapter.translate_errors():
        if isinstance(dispatch, Worker):
            # Dispatch only inspected the checkout; install the merged data now.
            dispatch.data = dict(fallback.data)
            adapter.run_single_copy(dispatch)
            return
        with fallback.worker(dispatch.locator, dispatch.ref) as worker:
            adapter.template_snapshot(worker)
            adapter.run_single_copy(worker)


def create_project(options: CreateOptions, invocation_dir: Path) -> None:
    destination = invocation_dir / options.destination
    if "\x00" in str(destination):
        raise ScafValidationError(f"Destination {str(destination)!r} contains NUL.")
    if os.path.lexists(destination):
        raise ScafValidationError(f"Destination '{destination}' already exists.")

    answers_file = (
        None if options.answers_file is None else invocation_dir / options.answers_file
    )
    data = load_create_answers(answers_file, injected={})
    injected = options.injected_answers
    fallback = FallbackRequest(destination, data, options.defaults)
    with (
        TemporaryDirectory(prefix="scaf-create-") as scratch,
        ResolutionWorkspace(Path(scratch)) as workspace,
    ):
        dispatch = resolve_dispatch(
            workspace, options.parent_repo, options.vcs_ref, invocation_dir, fallback
        )
        if not isinstance(dispatch, ResolvedSource):
            _copy_single(
                dispatch, replace(fallback, data=_merge_create_answers(data, injected))
            )
            return

        if "is_project_slug" in injected:
            config = Copier81Compatibility.parent_config(dispatch.root / "copier.yaml")
            if "is_project_slug" not in config:
                injected = {
                    key: value
                    for key, value in injected.items()
                    if key != "is_project_slug"
                }
        data = _merge_create_answers(data, injected)
        analysis = resolve_composition(
            CandidateRequest(
                workspace,
                dispatch,
                AnswerInputs(data, options.defaults, True, False),
                destination.name,
                finalize_tasks=True,
            )
        )
        candidate = build_compose_candidate(analysis)

        def render(staging_root: Path) -> None:
            staging.write_candidate(staging_root, candidate.files, candidate.state)
            before = _snapshot_metadata(staging_root)
            parent_tasks.run_parent_tasks(
                analysis.parent_render.deferred_tasks, staging_root
            )
            if _snapshot_metadata(staging_root) != before:
                raise ScafTemplateError(
                    "Parent tasks changed staged .scaf/ metadata. Remove any task writes to .scaf/."
                )

        staging.stage_create(destination, render)
