from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from copier import Worker
from jinja2 import Environment

from .copier_compat import Copier81Compatibility
from .sources import ResolvedSource


@dataclass(frozen=True)
class CollectedQuestions:
    answers: Mapping[str, object]
    secret_questions: frozenset[str]


@dataclass(frozen=True)
class ParentQuestions(CollectedQuestions):
    environment: Environment
    question_names: frozenset[str]
    render_answers: Mapping[str, object]


@contextmanager
def _question_worker(
    adapter: Copier81Compatibility,
    source: ResolvedSource | Path,
    supplied: Mapping[str, object],
    defaults: bool,
    quiet: bool,
) -> Iterator[Worker]:
    working_copy = isinstance(source, Path)
    root, ref = (source, None) if working_copy else (source.root, source.commit)
    # No ambient .copier-answers.yml or project files should affect questions.
    with (
        TemporaryDirectory() as scratch,
        adapter.translate_errors(confine_config=True),
        Worker(
            src_path=str(root),
            vcs_ref=ref,
            dst_path=Path(scratch),
            data=dict(supplied),
            defaults=defaults,
            quiet=quiet,
            unsafe=True,
        ) as worker,
    ):
        if working_copy:
            adapter.use_working_copy(worker, root)
        yield worker


def validate_questions(
    source: ResolvedSource | Path,
    supplied: Mapping[str, object],
    *,
    child_name: str | None = None,
    source_paths: tuple[str, ...] | None = None,
) -> None:
    """Load trusted Copier questions and check supplied keys without collecting answers."""
    adapter = Copier81Compatibility(child_name=child_name)
    with _question_worker(
        adapter, source, supplied, defaults=True, quiet=True
    ) as worker:
        adapter.validate_questions(worker, source_paths=source_paths)


@contextmanager
def parent_questions(
    source: ResolvedSource,
    supplied: Mapping[str, object],
    defaults: bool,
    interactive: bool,
    ignore_removed: bool,
    *,
    stored: bool = False,
    require_secret_defaults: bool = False,
    declarations: Mapping[str, object] | None = None,
) -> Iterator[ParentQuestions]:
    adapter = Copier81Compatibility(ignore_removed=ignore_removed)
    with _question_worker(
        adapter, source, supplied, defaults or not interactive, not interactive
    ) as worker:
        if declarations is not None:
            adapter.use_parent_config(worker, declarations)
        answers = adapter.collect_answers(
            worker, stored=stored, require_secret_defaults=require_secret_defaults
        )
        question_names, render_answers = adapter.parent_answer_context(worker)
        yield ParentQuestions(
            answers,
            adapter.secret_questions(worker),
            adapter.answer_environment(worker),
            question_names,
            render_answers,
        )


def collect_parent_answers(
    source: ResolvedSource,
    supplied: Mapping[str, object],
    defaults: bool,
    interactive: bool,
    ignore_removed: bool,
    *,
    require_secret_defaults: bool = False,
) -> Mapping[str, object]:
    with parent_questions(
        source,
        supplied,
        defaults,
        interactive,
        ignore_removed,
        require_secret_defaults=require_secret_defaults,
    ) as questions:
        return questions.answers


@contextmanager
def child_questions(
    child_name: str, source: ResolvedSource, supplied: Mapping[str, object]
) -> Iterator[CollectedQuestions]:
    adapter = Copier81Compatibility(child_name=child_name)
    with _question_worker(
        adapter, source, supplied, defaults=True, quiet=True
    ) as worker:
        yield CollectedQuestions(
            adapter.collect_answers(worker), adapter.secret_questions(worker)
        )


def resolve_child_answers(
    child_name: str, source: ResolvedSource, supplied: Mapping[str, object]
) -> Mapping[str, object]:
    with child_questions(child_name, source, supplied) as questions:
        return questions.answers
