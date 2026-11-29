from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from copier import Worker

from .copier_compat import Copier81Compatibility
from .errors import ScafError, ScafTemplateError, ScafValidationError
from .inventory import FileRecord, collect_files
from .managed_paths import inspect_managed_path
from .manifest import DependencySpec
from .sources import ResolvedSource

_INTERNAL_ANSWERS = ".scaf-child-answers.yml"


@dataclass(frozen=True)
class ChildRender:
    name: str
    source: ResolvedSource
    answers: Mapping[str, object]
    files: Mapping[str, FileRecord]
    excluded: tuple[str, ...]
    suppressed: tuple[str, ...]
    context_paths: tuple[str, ...]


def render_child(
    name: str,
    source: ResolvedSource,
    spec: DependencySpec,
    answers: Mapping[str, object],
) -> ChildRender:
    if inspect_managed_path(source.root, "scaf.yaml").kind != "missing":
        raise ScafValidationError(
            f"Child {name!r} contains scaf.yaml; Compose must be flat."
        )

    adapter = Copier81Compatibility(child_name=name)
    with TemporaryDirectory(prefix="scaf-child-") as scratch:
        root = Path(scratch)
        try:
            with (
                adapter.translate_errors(),
                Worker(
                    src_path=str(source.root),
                    vcs_ref=source.commit,
                    dst_path=root,
                    answers_file=Path(_INTERNAL_ANSWERS),
                    data=dict(answers),
                    defaults=True,
                    unsafe=True,
                    quiet=True,
                    overwrite=False,
                ) as worker,
            ):
                adapter.render_without_tasks(worker)
        except ScafValidationError as error:
            raise ScafValidationError(f"Child {name!r}: {error}") from error
        except ScafTemplateError as error:
            raise ScafTemplateError(f"Child {name!r}: {error}") from error
        except ScafError:
            raise
        except Exception as error:
            raise ScafTemplateError(f"Child {name!r} render failed: {error}") from error

        try:
            for path in (_INTERNAL_ANSWERS, ".copier-answers.yml"):
                facts = inspect_managed_path(root, path)
                if facts.kind == "regular":
                    facts.path.unlink()
                elif facts.kind != "missing":
                    raise ScafValidationError(
                        f"Invalid rendered path '{path}': {facts.kind}."
                    )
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
