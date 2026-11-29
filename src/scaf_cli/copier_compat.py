from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

import copier
from copier import Worker
from copier.errors import InvalidTypeError, UnsafeTemplateError, UserMessageError
from copier.types import MISSING
from copier.user_data import AnswersMap, Question
from jinja2 import Environment, StrictUndefined, TemplateError
from prompt_toolkit.validation import ValidationError
from questionary import unsafe_prompt

from .errors import ScafAnswerError, ScafError, ScafTemplateError, ScafValidationError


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

    def collect_answers(self, worker: Worker) -> Mapping[str, object]:
        self.require_supported_version()
        worker._check_unsafe("copy")
        questions = worker.template.questions_data
        owner = "Parent" if self._child_name is None else f"Child {self._child_name!r}"
        unknown = worker.data.keys() - questions.keys()
        if unknown and not self._ignore_removed:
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
                if key in questions and key not in secret_defaults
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
                    answer = question.parse_answer(supplied)
                    # Copier's validator parses its input itself (e.g. JSON text).
                    if not question.validate_answer(supplied):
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
            ) as error:
                raise ScafAnswerError(f"{label}: {error}") from error
            answers.user[name] = answer
        worker.answers = answers
        return {
            name: value
            for name, value in answers.user.items()
            if name not in answers.hidden
        }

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
