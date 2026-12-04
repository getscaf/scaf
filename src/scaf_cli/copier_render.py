from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from copier import Worker

from .copier_compat import Copier81Compatibility, DeferredTask, render_diagnostic
from .errors import ScafError, ScafTemplateError, ScafValidationError
from .inventory import FileRecord, collect_files
from .managed_paths import inspect_managed_path
from .manifest import DependencySpec
from .paths import normalize_relative_path
from .sources import ResolvedSource

_CHILD_ANSWERS = ".scaf-child-answers.yml"
_PARENT_ANSWERS = ".scaf-parent-answers.yml"


def _remove_answers_artifacts(root: Path, internal_name: str) -> None:
    for path in (internal_name, ".copier-answers.yml"):
        facts = inspect_managed_path(root, path)
        if facts.kind == "regular":
            facts.path.unlink()
        elif facts.kind != "missing":
            raise ScafValidationError(f"Invalid rendered path '{path}': {facts.kind}.")


@dataclass(frozen=True)
class ChildRender:
    name: str
    source: ResolvedSource
    answers: Mapping[str, object]
    files: Mapping[str, FileRecord]
    excluded: tuple[str, ...]
    suppressed: tuple[str, ...]
    context_paths: tuple[str, ...]


@dataclass(frozen=True)
class ParentRender:
    files: Mapping[str, FileRecord]
    deferred_tasks: tuple[DeferredTask, ...]


def _make_render_root(scratch: str, folder_name: str) -> Path:
    if (
        normalize_relative_path(folder_name, "project folder name") != folder_name
        or "/" in folder_name
    ):
        raise ScafValidationError(f"Invalid project folder name: {folder_name!r}.")
    root = Path(scratch) / folder_name
    root.mkdir()
    return root


def render_parent(
    source: ResolvedSource,
    parent_answers: Mapping[str, object],
    scaf_context: Mapping[str, object],
    folder_name: str,
    *,
    finalize_tasks: bool = False,
    declarations: Mapping[str, object] | None = None,
) -> ParentRender:
    adapter = Copier81Compatibility()
    with TemporaryDirectory(prefix="scaf-parent-") as scratch:
        root = _make_render_root(scratch, folder_name)
        checkout = None
        try:
            with (
                adapter.translate_errors(confine_config=True),
                Worker(
                    src_path=str(source.root),
                    vcs_ref=source.commit,
                    dst_path=root,
                    answers_file=Path(_PARENT_ANSWERS),
                    data={**parent_answers, "scaf": scaf_context["scaf"]},
                    defaults=True,
                    unsafe=True,
                    quiet=True,
                ) as worker,
            ):
                checkout = worker.template.local_abspath
                if declarations is not None:
                    adapter.use_parent_config(worker, declarations)
                adapter.render_without_tasks(worker, parent=True)
                tasks = adapter.finalize_tasks(worker) if finalize_tasks else ()
            _remove_answers_artifacts(root, _PARENT_ANSWERS)
            return ParentRender(collect_files(root), tasks)
        except Exception as error:
            if isinstance(error, ScafError) and not isinstance(
                error, ScafTemplateError
            ):
                raise
            raise ScafTemplateError(
                render_diagnostic(error, checkout, "Parent render failed")
            ) from error


def render_child(
    name: str,
    source: ResolvedSource,
    spec: DependencySpec,
    answers: Mapping[str, object],
    folder_name: str,
) -> ChildRender:
    if inspect_managed_path(source.root, "scaf.yaml").kind != "missing":
        raise ScafValidationError(
            f"Child {name!r} contains scaf.yaml; Compose must be flat."
        )

    adapter = Copier81Compatibility(child_name=name)
    with TemporaryDirectory(prefix="scaf-child-") as scratch:
        root = _make_render_root(scratch, folder_name)
        checkout = None
        try:
            with (
                adapter.translate_errors(confine_config=True),
                Worker(
                    src_path=str(source.root),
                    vcs_ref=source.commit,
                    dst_path=root,
                    answers_file=Path(_CHILD_ANSWERS),
                    data=dict(answers),
                    defaults=True,
                    unsafe=True,
                    quiet=True,
                    overwrite=False,
                ) as worker,
            ):
                checkout = worker.template.local_abspath
                adapter.render_without_tasks(worker)
        except ScafValidationError as error:
            raise ScafValidationError(f"Child {name!r}: {error}") from error
        except ScafTemplateError as error:
            raise ScafTemplateError(f"Child {name!r}: {error}") from error
        except ScafError:
            raise
        except Exception as error:
            diagnostic = render_diagnostic(error, checkout, "Render failed")
            raise ScafTemplateError(f"Child {name!r}: {diagnostic}") from error

        try:
            _remove_answers_artifacts(root, _CHILD_ANSWERS)
            rendered = collect_files(root)
        except ScafValidationError as error:
            raise ScafValidationError(f"Child {name!r}: {error}") from error

    files: dict[str, FileRecord] = {}
    excluded: list[str] = []
    suppressed: list[str] = []
    context_paths: list[str] = []
    for path, record in rendered.items():
        if any(glob.matches(path) for glob in spec.exclude):
            excluded.append(path)
            continue
        files[path] = record
        if any(glob.matches(path) for glob in spec.suppress):
            suppressed.append(path)
        if any(glob.matches(path) for glob in spec.context):
            context_paths.append(path)

    return ChildRender(
        name,
        source,
        dict(answers),
        files,
        tuple(excluded),
        tuple(suppressed),
        tuple(context_paths),
    )
