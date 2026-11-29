import os
import stat
import sysconfig
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from yaml.error import MarkedYAMLError

from . import parent_tasks, staging
from .candidate import (
    AnswerInputs,
    CandidateRequest,
    DispatchResult,
    FallbackRequest,
    build_compose_candidate,
    copier_git_locator,
    resolve_composition,
    resolve_dispatch,
)
from .copier_compat import Copier81Compatibility
from .errors import ScafAnswerError, ScafTemplateError, ScafValidationError
from .manifest import _ManifestLoader
from .sources import ResolutionWorkspace
from .state_files import _check_yaml_cycles


@dataclass(frozen=True)
class CreateOptions:
    parent_repo: str
    destination: Path
    vcs_ref: str | None
    answers_file: Path | None
    defaults: bool
    injected_answers: Mapping[str, object]


_ANSWER_SCALARS = (type(None), bool, int, float, str)


def _answers_equal(left: object, right: object) -> bool:
    kind = type(left)
    if kind is not type(right):
        return False
    if kind in _ANSWER_SCALARS:
        return left == right
    if kind is list:
        return len(left) == len(right) and all(
            _answers_equal(a, b) for a, b in zip(left, right)
        )
    if kind is dict:
        if any(type(key) not in _ANSWER_SCALARS for key in (*left, *right)):
            return False
        right_by_typed_key = {(type(key), key): value for key, value in right.items()}
        return len(left) == len(right) and all(
            (type(key), key) in right_by_typed_key
            and _answers_equal(value, right_by_typed_key[type(key), key])
            for key, value in left.items()
        )
    return False


def _answers_yaml_diagnostic(path: Path, error: MarkedYAMLError) -> str:
    mark = error.problem_mark or error.context_mark
    location = f"{path}:{mark.line + 1}:{mark.column + 1}" if mark else str(path)
    problem = error.problem or "invalid YAML"
    # A mark's string representation shows the source line. The problem can
    # also quote input (e.g. a tag, alias, duplicate key, or unexpected token).
    for prefix in (
        "Duplicate YAML key",
        "could not determine a constructor for the tag",
        "found undefined alias",
        "found undefined tag handle",
        "duplicate tag handle",
        "found character",
        "found unknown escape character",
    ):
        if problem.startswith(prefix + " "):
            problem = prefix
            break
    problem = problem.split(", but found ", 1)[0].split(": ", 1)[0]
    return f"{location}: {problem}"


def load_create_answers(
    path: Path | None, injected: Mapping[str, object]
) -> dict[str, object]:
    data = {}
    if path is not None:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise ScafAnswerError(
                f"Cannot read answers file {str(path)!r}: {error.strerror or 'I/O error'}"
            ) from None
        except UnicodeError:
            raise ScafAnswerError(
                f"Answers file {str(path)!r} must be UTF-8."
            ) from None
        except ValueError:
            raise ScafAnswerError(f"Invalid answers-file path {str(path)!r}.") from None
        try:
            loaded = yaml.load(text, Loader=_ManifestLoader)  # nosec B506
            _check_yaml_cycles(loaded, set(), set())
        except MarkedYAMLError as error:
            raise ScafAnswerError(_answers_yaml_diagnostic(path, error)) from None
        except (ValueError, yaml.YAMLError, RecursionError, OverflowError):
            raise ScafAnswerError(
                f"Answers file {str(path)!r} contains invalid YAML."
            ) from None
        if loaded is not None:
            if not isinstance(loaded, dict) or not all(
                isinstance(key, str) for key in loaded
            ):
                raise ScafAnswerError(
                    f"Answers file '{path}' must contain a mapping with string keys."
                )
            data = loaded
    for key, value in injected.items():
        if key in data and not _answers_equal(data[key], value):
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


def _copy_single(dispatch: DispatchResult, fallback: FallbackRequest) -> None:
    adapter = Copier81Compatibility()
    with adapter.task_path(sysconfig.get_path("scripts")), adapter.translate_errors():
        if dispatch.worker is not None:
            adapter.run_single_copy(dispatch.worker)
            return
        source = dispatch.source
        locator = (
            str(dispatch.local_root)
            if source is None
            else copier_git_locator(source.resolved_locator)
        )
        with fallback.worker(
            locator, None if source is None else source.commit
        ) as worker:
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
    data = load_create_answers(answers_file, options.injected_answers)
    fallback = FallbackRequest(destination, data, options.defaults)
    with (
        TemporaryDirectory(prefix="scaf-create-") as scratch,
        ResolutionWorkspace(Path(scratch)) as workspace,
    ):
        dispatch = resolve_dispatch(
            workspace, options.parent_repo, options.vcs_ref, invocation_dir, fallback
        )
        if dispatch.mode == "single":
            _copy_single(dispatch, fallback)
            return

        assert dispatch.source is not None
        analysis = resolve_composition(
            CandidateRequest(
                workspace,
                dispatch.source,
                AnswerInputs(data, options.defaults, True, False),
                destination.name,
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
