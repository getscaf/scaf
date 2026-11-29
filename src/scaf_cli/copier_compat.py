import json
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import copier
import yaml
from copier import Worker
from copier.errors import InvalidTypeError, UnsafeTemplateError, UserMessageError
from copier.types import MISSING
from copier.user_data import AnswersMap, Question
from jinja2 import Environment, StrictUndefined, TemplateError
from prompt_toolkit.validation import ValidationError
from questionary import unsafe_prompt

from .errors import ScafAnswerError, ScafError, ScafTemplateError, ScafValidationError
from .managed_paths import inspect_managed_path


def _validate_checkout(checkout: Path) -> None:
    ancestors: set[Path] = set()
    visited: set[Path] = set()

    def visit(directory: Path, real_directory: Path) -> None:
        if real_directory in ancestors:
            path = directory.relative_to(checkout).as_posix()
            raise ScafValidationError(f"Unsafe source directory cycle at '{path}'.")
        if real_directory in visited:
            return
        ancestors.add(real_directory)
        for entry in sorted(directory.iterdir()):
            path = entry.relative_to(checkout).as_posix()
            if path == ".git":
                continue
            mode = entry.lstat().st_mode
            resolved = real_directory / entry.name
            if stat.S_ISLNK(mode):
                try:
                    resolved = entry.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ScafValidationError(
                        f"Invalid source symlink '{path}': {error}"
                    ) from error
                if not resolved.is_relative_to(checkout):
                    raise ScafValidationError(f"Unsafe source symlink '{path}'.")
                mode = resolved.lstat().st_mode
            if stat.S_ISDIR(mode):
                visit(entry, resolved)
            elif not stat.S_ISREG(mode):
                raise ScafValidationError(f"Invalid non-regular source path '{path}'.")

        ancestors.remove(real_directory)
        visited.add(real_directory)

    visit(checkout, checkout)


def _validate_copy_root(checkout: Path, copy_root: Path) -> None:
    if not copy_root.is_relative_to(checkout):
        raise ScafValidationError(f"Invalid template subdirectory '{copy_root}'.")
    if copy_root != checkout:
        relative = copy_root.relative_to(checkout).as_posix()
        if inspect_managed_path(checkout, relative).kind != "directory":
            raise ScafValidationError(f"Invalid template subdirectory '{relative}'.")


@dataclass(frozen=True)
class DeferredTask:
    command: str | tuple[str, ...]
    extra_env: Mapping[str, str]


class Copier81Compatibility:
    def __init__(
        self, *, child_name: str | None = None, ignore_removed: bool = False
    ) -> None:
        self.require_supported_version()
        self._child_name = child_name
        self._ignore_removed = ignore_removed

    @staticmethod
    def require_supported_version() -> None:
        if copier.__version__ != "8.1.0":
            raise ScafTemplateError(
                f"Scaf Compose requires Copier 8.1.0; found {copier.__version__}."
            )

    def collect_answers(
        self, worker: Worker, *, resolved: bool = False
    ) -> Mapping[str, object]:
        """Validate answers; on render replay, keep non-question context data."""
        self.require_supported_version()
        owner = "Parent" if self._child_name is None else f"Child {self._child_name!r}"
        # The config and the Jinja loader can read files above _subdirectory.
        try:
            _validate_checkout(worker.template.local_abspath)
        except ScafValidationError as error:
            raise ScafValidationError(f"{owner}: {error}") from error
        worker._check_unsafe("copy")
        questions = worker.template.questions_data
        unknown = worker.data.keys() - questions.keys()
        if unknown and not (self._ignore_removed or resolved):
            names = ", ".join(repr(name) for name in sorted(unknown))
            raise ScafValidationError(f"{owner} has unknown questions: {names}")

        # Mirror Copier 8.1.0 Worker._ask(), with question-specific errors and
        # with update requiring template defaults for secret parent questions.
        secret_defaults = self.secret_questions(worker) if self._ignore_removed else ()
        answers = AnswersMap(
            user_defaults={
                key: value
                for key, value in worker.user_defaults.items()
                if key not in secret_defaults
            },
            init={
                key: value
                for key, value in worker.data.items()
                if (key in questions or resolved) and key not in secret_defaults
            },
            last={
                key: value
                for key, value in worker.subproject.last_answers.items()
                if key not in secret_defaults
            },
            metadata=worker.template.metadata,
        )
        environment = worker.jinja_env
        for name, details in questions.items():
            label = f"{owner} answer {name!r}"
            try:
                question = Question(
                    answers=answers, jinja_env=environment, var_name=name, **details
                )
                secret_default = name in secret_defaults
                if secret_default and question.default is MISSING:
                    raise ScafAnswerError(f"{label} has no default for update")
                if not question.get_when():
                    answers.hide(name)
                    if question.default is MISSING:
                        continue
                if name in answers.init:
                    supplied = answers.init[name]
                    validation_input = supplied
                    if resolved:
                        # Copier treats strings and YAML bytes as serialized
                        # input. Re-encode for validation, not for rendering.
                        type_name = question.get_type_name()
                        if type_name == "json" and isinstance(supplied, str):
                            validation_input = json.dumps(supplied)
                        elif type_name == "yaml" and isinstance(supplied, (str, bytes)):
                            validation_input = yaml.safe_dump(supplied)
                        answer = supplied
                    else:
                        answer = question.parse_answer(supplied)
                    # Copier's validator parses its input itself (e.g. JSON text).
                    if not question.validate_answer(validation_input):
                        raise ScafAnswerError(f"{label} is invalid")
                elif worker.defaults or secret_default:
                    answer = question.get_default()
                    if answer is MISSING:
                        raise ScafAnswerError(f"{label} is required")
                else:
                    answer = unsafe_prompt(
                        [question.get_questionary_structure()],
                        answers={name: question.get_default()},
                    )[name]
            except (
                ValueError,
                InvalidTypeError,
                ValidationError,
                TemplateError,
                yaml.YAMLError,
            ) as error:
                raise ScafAnswerError(f"{label}: {error}") from error
            answers.user[name] = answer
        worker.answers = answers
        return {
            name: value
            for name, value in answers.user.items()
            if name not in answers.hidden
        }

    def render_without_tasks(self, worker: Worker) -> None:
        self.require_supported_version()
        self.collect_answers(worker, resolved=True)
        copy_root = worker.template_copy_root
        _validate_copy_root(worker.template.local_abspath, copy_root)

        # Copier checks existing bytes before writing, so validate the destination
        # before even asking it whether this path may be rendered.
        destination = worker.dst_path.absolute()
        render_allowed = worker._render_allowed
        solve_conflict = worker._solve_render_conflict

        def checked_render_allowed(path: Path, **kwargs: object) -> bool:
            is_dir = kwargs.get("is_dir", False)
            if is_dir and path == Path("."):
                facts = inspect_managed_path(destination.parent, destination.name)
            else:
                facts = inspect_managed_path(destination, path.as_posix())
            expected = "directory" if is_dir else "regular"
            if facts.kind not in {"missing", expected}:
                raise ScafValidationError(
                    f"Invalid rendered path '{path}': {facts.kind}."
                )
            if (
                facts.kind == "regular"
                and not kwargs.get("is_symlink", False)
                and facts.path.read_bytes() == kwargs.get("expected_contents", b"")
            ):
                return False
            return render_allowed(path, **kwargs)

        def reject_conflict(path: Path) -> bool:
            raise ScafValidationError(f"Multiple source entries render to '{path}'.")

        worker._render_allowed = checked_render_allowed
        worker._solve_render_conflict = reject_conflict
        try:
            worker._render_folder(copy_root)
        finally:
            worker._solve_render_conflict = solve_conflict
            worker._render_allowed = render_allowed

    def answer_environment(self, worker: Worker) -> Environment:
        self.require_supported_version()
        return worker.jinja_env.overlay(undefined=StrictUndefined)

    def secret_questions(self, worker: Worker) -> frozenset[str]:
        self.require_supported_version()
        return frozenset(worker.template.secret_questions)

    def finalize_tasks(self, worker: Worker) -> tuple[DeferredTask, ...]:
        self.require_supported_version()
        result: list[DeferredTask] = []
        for task in worker.template.tasks:
            if isinstance(task.cmd, str):
                command: str | tuple[str, ...] = worker._render_string(task.cmd)
            else:
                command = tuple(worker._render_string(str(part)) for part in task.cmd)
            result.append(DeferredTask(command=command, extra_env=dict(task.extra_env)))
        return tuple(result)

    @staticmethod
    @contextmanager
    def translate_errors() -> Iterator[None]:
        try:
            yield
        except ScafError:
            raise
        except KeyboardInterrupt as error:  # includes CopierAnswersInterrupt
            raise ScafTemplateError("Execution stopped by user") from error
        except (UserMessageError, UnsafeTemplateError) as error:
            raise ScafTemplateError("\n".join(map(str, error.args))) from error
