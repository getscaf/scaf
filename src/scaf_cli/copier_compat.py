import json
import os
import stat
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from glob import iglob
from pathlib import Path, PureWindowsPath
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from traceback import walk_tb

import copier
import yaml
from copier import Worker, template, vcs
from copier.errors import (
    ConfigFileError,
    InvalidTypeError,
    UnsafeTemplateError,
    UserMessageError,
)
from copier.template import load_template_config
from copier.types import MISSING
from copier.user_data import AnswersMap, Question
from jinja2 import Environment, StrictUndefined, TemplateError
from plumbum import ProcessExecutionError, local
from prompt_toolkit.validation import ValidationError
from questionary import unsafe_prompt
from yamlinclude import YamlIncludeConstructor
from yamlinclude.readers import get_reader_class_by_name, get_reader_class_by_path

from .errors import (
    ScafAnswerError,
    ScafConflictError,
    ScafError,
    ScafResolveError,
    ScafTemplateError,
    ScafValidationError,
)
from .filters import register_builtin_filters
from .managed_paths import claim_copy_destination, inspect_managed_path
from .manifest import yaml_error_position
from .paths import case_alias_groups, normalize_relative_path, path_key


def render_diagnostic(error: Exception, checkout: Path | None, fallback: str) -> str:
    # Jinja rewrites render frames to the unrendered template filename and line.
    location = fallback
    if checkout is not None:
        for frame, line in walk_tb(error.__traceback__):
            path = Path(frame.f_code.co_filename)
            if path.is_relative_to(checkout):
                location = f"In {path.relative_to(checkout).as_posix()}, line {line}"
    detail = (
        str(error) if isinstance(error, ScafTemplateError) else type(error).__name__
    )
    return f"{location}: {detail}"


class _ConfinedInclude(YamlIncludeConstructor):
    """Copier 8.1 uses one root-relative include constructor for all YAML files."""

    def load(
        self,
        loader,
        pathname,
        recursive=False,
        encoding="",
        default=YamlIncludeConstructor.__notfound_default__,
        reader="",
    ):
        root = Path(self.base_dir).resolve()
        message = f"Invalid !include {pathname!r} in {loader.name}:"
        if not isinstance(pathname, str):
            raise ScafValidationError(f"{message} expected a path string.")
        directory_only = pathname.endswith((os.sep, os.altsep or os.sep))
        pattern = Path(pathname)
        if pattern.is_absolute() or PureWindowsPath(pathname).anchor:
            raise ScafValidationError(f"{message} use a path relative to {root}.")

        def confined(path: Path) -> Path:
            try:
                resolved = path.resolve()
            except (OSError, RuntimeError, ValueError) as error:
                raise ScafValidationError(f"{message} {error}") from error
            if not resolved.is_relative_to(root):
                raise ScafValidationError(f"{message} {path} is outside {root}.")
            return resolved

        def matches(directory, parts, seen):
            # Check each directory before glob lists it. The real paths in
            # seen prevent recursive globbing through symlink loops.
            if not parts:
                if not directory_only and directory.is_file():
                    yield directory, confined(directory)
                return
            if not directory.is_dir():
                return
            resolved = confined(directory)
            part, *tail = parts
            if part == "**" and recursive:
                yield from matches(directory, tail, seen)
                if resolved not in seen:
                    for name in iglob("*", root_dir=resolved):
                        yield from matches(directory / name, parts, seen | {resolved})
            else:
                names = (
                    iglob(part, root_dir=resolved)
                    if any(c in part for c in "*?[")
                    else (part,)
                )
                for name in names:
                    yield from matches(directory / name, tail, frozenset())

        def read(path, resolved):
            reader_class = (
                get_reader_class_by_name(reader)
                if reader
                else get_reader_class_by_path(str(path))
            )
            return reader_class(
                resolved,
                encoding=encoding or self.encoding or self.DEFAULT_ENCODING,
                loader=loader,
                persist_anchors=False,
            )()

        path = root / pattern
        resolved = confined(path)
        if any(c in pathname for c in "*?["):
            parts = pattern.parts
            if recursive and parts[-1] == "**" and not directory_only:
                # A final ** includes files at every depth, not just directories.
                parts = (*parts, "*")
            return [
                read(path, resolved)
                for path, resolved in matches(root, parts, frozenset())
            ]
        if not resolved.exists() and default is not self.__notfound_default__:
            return default
        if directory_only or not resolved.is_file():
            raise ScafValidationError(f"{message} {path} is not a regular file.")
        return read(path, resolved)


def _load_confined_config(config_path: Path, quiet: bool = False) -> dict:
    # Keep Copier's flattening, special-list merging and config diagnostics;
    # replace only the include constructor it installs on its YAML loader.
    original = template.YamlIncludeConstructor
    template.YamlIncludeConstructor = _ConfinedInclude
    try:
        if not config_path.resolve().is_relative_to(config_path.parent.resolve()):
            raise ScafValidationError(
                f"Copier config {config_path} is outside its source root."
            )
        config = load_template_config(config_path, quiet=quiet)
    except ScafError:
        raise
    except Exception as error:
        raise ScafValidationError(
            f"{config_path}{yaml_error_position(error)}: invalid Copier YAML ({type(error).__name__})"
        ) from None
    finally:
        template.YamlIncludeConstructor = original
    for key in config:
        if not isinstance(key, str):
            raise ScafValidationError(
                f"Invalid Copier declaration name {key!r} in {config_path}: expected a string."
            )
    return config


def _validate_checkout(checkout: Path, source_paths: tuple[str, ...] | None) -> None:
    # A working copy can contain ignored files. Only visit Git's paths and
    # their ancestors; an ancestor may itself have become a symlink.
    selected: dict[Path, set[str]] = {}
    if source_paths is not None:
        for path in source_paths:
            directory = checkout
            for part in Path(path).parts:
                selected.setdefault(directory, set()).add(part)
                directory /= part

    ancestors: set[Path] = set()
    visited: set[Path] = set()

    def visit(directory: Path, real_directory: Path) -> None:
        if real_directory in visited:
            return
        ancestors.add(real_directory)
        entries = (
            directory.iterdir()
            if source_paths is None
            else (directory / name for name in selected.get(real_directory, ()))
        )
        for entry in sorted(entries):
            path = entry.relative_to(checkout).as_posix()
            if path == ".git":
                continue
            try:
                mode = entry.lstat().st_mode
            except FileNotFoundError:
                if source_paths is None:
                    raise
                continue  # A cached path can be deleted or absent in a sparse checkout.
            resolved = real_directory / entry.name
            symlink = stat.S_ISLNK(mode)
            if symlink:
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
                if resolved in ancestors:
                    raise ScafValidationError(
                        f"Unsafe source directory cycle at '{path}'."
                    )
                # A symlink edge uses the Git-selected entries of its confined target.
                visit(entry, resolved)
            elif not stat.S_ISREG(mode):
                raise ScafValidationError(f"Invalid non-regular source path '{path}'.")

        ancestors.remove(real_directory)
        visited.add(real_directory)

    visit(checkout, checkout)


def _validate_copy_root(
    checkout: Path, copy_root: Path, *, allow_missing: bool = False
) -> bool:
    """Validate the copy root and report whether it exists."""
    if not copy_root.is_relative_to(checkout):
        raise ScafValidationError(f"Invalid template subdirectory '{copy_root}'.")
    if copy_root != checkout:
        relative = copy_root.relative_to(checkout).as_posix()
        kind = inspect_managed_path(checkout, relative).kind
        if allow_missing and kind == "missing":
            return False
        if kind != "directory":
            raise ScafValidationError(f"Invalid template subdirectory '{relative}'.")
    return True


def _configure_parent_environment(environment: Environment, scaf: object) -> None:
    environment.undefined = StrictUndefined
    register_builtin_filters(environment)
    native_getitem = environment.getitem
    native_getattr = environment.getattr

    # Hold references for the render lifetime so no tracked identity can be
    # reused, while the namespace itself stays plain data for YAML/JSON filters.
    namespace_maps: dict[int, Mapping] = {}

    def track_maps(value: object) -> None:
        if isinstance(value, Mapping) and id(value) not in namespace_maps:
            namespace_maps[id(value)] = value
            for child in value.values():
                track_maps(child)

    track_maps(scaf)

    def namespace_item(obj, key):
        try:
            return obj[key]
        except (KeyError, TypeError):
            return environment.undefined(obj=obj, name=key)

    def parent_getitem(obj, key):
        if id(obj) in namespace_maps:
            return namespace_item(obj, key)
        return native_getitem(obj, key)

    def parent_getattr(obj, key):
        if id(obj) in namespace_maps:
            return namespace_item(obj, key)
        return native_getattr(obj, key)

    environment.getitem = parent_getitem
    environment.getattr = parent_getattr


def _normalize_rendered_path(output: Path, source: Path) -> str:
    try:
        return normalize_relative_path(output.as_posix(), "rendered path")
    except ScafValidationError:
        raise ScafValidationError(
            f"Invalid rendered path for {source.as_posix()!r}: "
            "expected a relative path without '..', backslashes, or NUL bytes."
        ) from None


def _parent_render_paths(worker: Worker, copy_root: Path) -> dict[Path, Path]:
    """Map eligible paths before content rendering, without Copier's sibling precedence."""
    suffix = worker.template.templates_suffix
    answers_path = worker.answers_relpath
    paths = {Path("."): Path(".")}
    file_sources: dict[Path, tuple[bool, Path]] = {}

    def visit(directory: Path, dst: Path) -> None:
        for entry in directory.iterdir():
            is_dir = (
                not (entry.is_symlink() and worker.template.preserve_symlinks)
                and entry.is_dir()
            )
            templated = bool(suffix and not is_dir and entry.name.endswith(suffix))
            name = entry.name.removesuffix(suffix) if templated else entry.name
            rendered = worker._render_string(name)
            if not rendered:
                continue
            if rendered == str(answers_path):
                rendered = answers_path.name
            source = entry.relative_to(copy_root)
            authored = Path("template") / source
            output = Path(_normalize_rendered_path(dst / rendered, authored))
            if worker.match_exclude(output):
                continue
            paths[source] = output
            if is_dir:
                visit(entry, output)
            elif suffix:
                earlier_type, earlier = file_sources.setdefault(
                    output, (templated, authored)
                )
                if earlier_type != templated:
                    raise ScafValidationError(
                        f"Static and templated parent files {earlier.as_posix()!r} "
                        f"and {authored.as_posix()!r} render to the same path."
                    )

    visit(copy_root, Path("."))
    return paths


@dataclass(frozen=True)
class DeferredTask:
    command: str | tuple[str, ...]
    extra_env: Mapping[str, str]
    authored_command: str | tuple[str, ...]


class _AuthoredAnswerMessage(ValidationError):
    """A message emitted by rendering an actual template validator."""


_SCALAR_ANSWER_TYPES = {"bool": bool, "float": float, "int": int, "str": str}
_JSON_SCALAR_TYPES = (*_SCALAR_ANSWER_TYPES.values(), type(None))


def _is_json_value(value: object) -> bool:
    if type(value) in _JSON_SCALAR_TYPES:
        return True
    if isinstance(value, list):
        return all(_is_json_value(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _is_json_value(item) for key, item in value.items()
        )
    return False


class _AnswerQuestion(Question):
    # Mirror Copier 8.1's choice matching, but keep the selected choice's
    # validator output separate from failures while rendering/casting choices.
    def parse_answer(self, answer: object) -> object:
        parsed = self.cast_answer(answer)
        self._require_choice(parsed)
        return parsed

    def _require_choice(self, parsed: object) -> None:
        choices = self._formatted_choices
        if not choices:
            return
        for choice in choices:
            if parsed == self.cast_answer(choice.value):
                if choice.disabled:
                    raise _AuthoredAnswerMessage(message=choice.disabled)
                return
        raise ValueError("Invalid choice")

    def validate_answer(
        self, answer: object, *, ignore_parse_failure: bool = False
    ) -> bool:
        try:
            parsed = self.parse_answer(answer)
        except _AuthoredAnswerMessage:
            if ignore_parse_failure:
                return True
            raise
        except Exception:
            return ignore_parse_failure
        return self._validate_parsed_answer(parsed)

    def validate_decoded_answer(self, value: object, expected: str) -> bool:
        """Validate an already-typed value without a raw-input cast."""
        scalar = _SCALAR_ANSWER_TYPES.get(expected)
        if scalar is not None and type(value) is not scalar:
            return False
        if expected == "json" and not _is_json_value(value):
            return False
        # State values and exact mapping results are already YAML-safe.
        self._require_choice(value)
        return self._validate_parsed_answer(value)

    def _validate_parsed_answer(self, parsed: object) -> bool:
        try:
            message = self.render_value(self.validator, {self.var_name: parsed})
            has_message = bool(message.strip())
        except Exception:
            return False
        if has_message:
            raise _AuthoredAnswerMessage(message=message)
        return True


class Copier81Compatibility:
    _clone_workspace: Path | None = None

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

    @classmethod
    @contextmanager
    def clone_directories(cls, root: Path) -> Iterator[None]:
        """Contain Copier 8.1 clones, including clones that fail before caching."""
        cls.require_supported_version()
        previous = cls._clone_workspace
        if previous == root:
            yield
            return
        original = vcs.mkdtemp
        with TemporaryDirectory(dir=root) as scratch:

            def allocate(*, prefix: str, dir: str = scratch) -> str:
                return original(prefix=prefix, dir=dir)

            vcs.mkdtemp = allocate
            cls._clone_workspace = root
            try:
                yield
            finally:
                cls._clone_workspace = previous
                vcs.mkdtemp = original

    @staticmethod
    def template_snapshot(worker: Worker) -> Path:
        Copier81Compatibility.require_supported_version()
        with Copier81Compatibility.translate_errors():
            try:
                return worker.template.local_abspath
            except ProcessExecutionError as error:
                raise ScafResolveError(
                    f"Cannot snapshot template {worker.src_path!r}: {error}"
                ) from error

    @staticmethod
    def use_working_copy(worker: Worker, root: Path) -> None:
        # Seed Copier's cached path before it can clone or select a ref.
        worker.template.local_abspath = root

    @staticmethod
    @contextmanager
    def task_path(scripts: str) -> Iterator[None]:
        Copier81Compatibility.require_supported_version()
        with local.env(PATH=f"{scripts}{os.pathsep}{local.env['PATH']}"):
            yield

    @staticmethod
    def use_parent_config(worker: Worker, declarations: Mapping[str, object]) -> None:
        # Workers filter and consume their own copy of Copier's raw config.
        worker.template._raw_config = deepcopy(dict(declarations))

    @staticmethod
    def parent_config(config_path: Path) -> dict:
        root = config_path.parent
        try:
            with Copier81Compatibility.translate_errors(
                confine_config=True, quiet_config=True
            ):
                parent = template.Template(str(root))
                parent.local_abspath = root
                # Keep Copier's duplicate-config check before caching declarations.
                return parent._raw_config
        except (OSError, TypeError, ConfigFileError) as error:
            raise ScafValidationError(
                f"{config_path}: invalid Copier config ({type(error).__name__})"
            ) from error

    @staticmethod
    def _validate_tasks(worker: Worker) -> None:
        tasks = worker.template.config_data.get("tasks", [])
        if not isinstance(tasks, list):
            raise ScafTemplateError("Invalid _tasks: expected a list of task commands.")
        for index, task in enumerate(tasks):
            if not (
                isinstance(task, str)
                or (
                    isinstance(task, list)
                    and task
                    and all(isinstance(arg, str) for arg in task)
                )
            ):
                raise ScafTemplateError(
                    f"Invalid _tasks[{index}]: expected a command string or a non-empty list of strings."
                )

    @staticmethod
    def run_single_copy(worker: Worker) -> None:
        Copier81Compatibility.require_supported_version()
        with Copier81Compatibility.translate_errors(), ExitStack() as copy_scope:
            ask = worker._ask
            cleanup_on_error = worker.cleanup_on_error

            def ask_and_claim() -> None:
                # Keep the native render and task flow, but use named answer errors.
                Copier81Compatibility().collect_answers(worker, single=True)
                copy_scope.enter_context(
                    claim_copy_destination(worker.subproject.local_abspath)
                )

            try:
                Copier81Compatibility._validate_tasks(worker)
                # Only the identity-checked context may clean up this path.
                worker.cleanup_on_error = False
                worker._ask = ask_and_claim
                worker.run_copy()
            except (KeyboardInterrupt, SystemExit) as error:
                raise ScafTemplateError("Execution stopped by user") from error
            except CalledProcessError as error:
                code = error.returncode
                detail = f"signal {-code}" if code < 0 else f"exit status {code}"
                raise ScafTemplateError(
                    f"Template task failed: {detail}. See Copier output above."
                ) from error
            except TemplateError as error:
                raise ScafTemplateError(
                    render_diagnostic(
                        error, worker.template.local_abspath, "Template copy failed"
                    )
                ) from error
            except OSError as error:
                detail = type(error).__name__
                # Copier 8.1 keeps the task index in its native execution frame.
                # Read only the index, without touching its rendered command.
                for frame, _ in walk_tb(error.__traceback__):
                    if frame.f_code is Worker._execute_tasks.__code__:
                        index = frame.f_locals.get("i")
                        task = f"task {index + 1}" if isinstance(index, int) else "task"
                        raise ScafTemplateError(
                            f"Template {task} failed: {detail}."
                        ) from error
                raise ScafTemplateError(f"Template copy failed: {error}") from error
            except (ConfigFileError, InvalidTypeError) as error:
                raise ScafTemplateError(f"Template copy failed: {error}") from error
            finally:
                worker.cleanup_on_error = cleanup_on_error
                worker._ask = ask

    @property
    def _owner(self) -> str:
        return "Parent" if self._child_name is None else f"Child {self._child_name!r}"

    def _validate_question_checkout(
        self, worker: Worker, source_paths: tuple[str, ...] | None = None
    ) -> None:
        # The config and the Jinja loader can read files above _subdirectory.
        try:
            _validate_checkout(self.template_snapshot(worker), source_paths)
        except ScafValidationError as error:
            raise ScafValidationError(f"{self._owner}: {error}") from error

    def _validate_answer_keys(
        self, supplied: Mapping[str, object], questions: Mapping[str, object]
    ) -> None:
        unknown = supplied.keys() - questions.keys()
        if unknown:
            names = ", ".join(repr(name) for name in sorted(unknown))
            raise ScafValidationError(f"{self._owner} has unknown questions: {names}")

    def validate_questions(
        self, worker: Worker, *, source_paths: tuple[str, ...] | None = None
    ) -> None:
        """Load Copier's declarations and extensions without evaluating answers."""
        self._validate_question_checkout(worker, source_paths)
        try:
            worker._check_unsafe("copy")
            questions = worker.template.questions_data
            self.answer_environment(worker)
        except (
            ValueError,
            TypeError,
            OSError,
            RecursionError,
        ) as error:
            raise ScafTemplateError(
                f"{self._owner}: invalid Copier config: {error}"
            ) from error
        self._validate_answer_keys(worker.data, questions)

    def collect_answers(
        self,
        worker: Worker,
        *,
        resolved: bool = False,
        stored: bool = False,
        typed_names: frozenset[str] = frozenset(),
        single: bool = False,
        require_secret_defaults: bool = False,
    ) -> Mapping[str, object]:
        """Validate answers; keep non-question data in single copy and render replay."""
        self.require_supported_version()
        if not (single or resolved):  # Render replay validates before setup.
            self._validate_question_checkout(worker)
        worker._check_unsafe("copy")
        questions = worker.template.questions_data
        if not (self._ignore_removed or resolved or single):
            self._validate_answer_keys(worker.data, questions)

        # Mirror Copier 8.1.0 Worker._ask(), with question-specific errors and
        # with update requiring template defaults for secret parent questions.
        secret_defaults = (
            self.secret_questions(worker) if require_secret_defaults else ()
        )
        answers = AnswersMap(
            user_defaults={
                key: value
                for key, value in worker.user_defaults.items()
                if key not in secret_defaults
            },
            init={
                key: value
                for key, value in worker.data.items()
                if (key in questions or resolved or single)
                and key not in secret_defaults
            },
            last={
                key: value
                for key, value in worker.subproject.last_answers.items()
                if key not in secret_defaults
            },
            metadata=worker.template.metadata,
        )
        environment = worker.jinja_env
        owner = "Template" if single else self._owner
        for name, details in questions.items():
            label = f"{owner} answer {name!r}"
            expected = "a valid declared type"
            secret_default = name in secret_defaults
            missing_default = False
            try:
                question = _AnswerQuestion(
                    answers=answers, jinja_env=environment, var_name=name, **details
                )
                if not question.get_when():
                    answers.hide(name)
                    if question.default is MISSING:
                        continue
                elif secret_default and question.default is MISSING:
                    missing_default = True
            except Exception:
                raise ScafAnswerError(
                    f"{label}: invalid answer (expected {expected})"
                ) from None
            if missing_default:
                raise ScafAnswerError(f"{label} has no default for update")

            try:
                # Copier verifies this is a supported type before returning it.
                expected = question.get_type_name()
                decoded = stored or (
                    name in typed_names and expected in {"yaml", "json"}
                )
                if decoded and name in answers.init:
                    answer = answers.init[name]
                    if not question.validate_decoded_answer(answer, expected):
                        raise ValueError("Invalid answer")
                elif name in answers.init:
                    supplied = answers.init[name]
                    validation_input = supplied
                    if resolved:
                        # Copier treats strings and YAML bytes as serialized
                        # input. Re-encode for validation, not for rendering.
                        if expected == "json" and isinstance(supplied, str):
                            validation_input = json.dumps(supplied)
                        elif expected == "yaml" and isinstance(supplied, (str, bytes)):
                            validation_input = yaml.safe_dump(supplied)
                        answer = supplied
                    else:
                        answer = question.parse_answer(supplied)
                        if single:
                            validation_input = answer
                    # Native Copier ignores a failed second parse, including a
                    # disabled choice, but not a message from the question validator.
                    if not question.validate_answer(
                        validation_input, ignore_parse_failure=single and not resolved
                    ):
                        raise ValueError("Invalid answer")
                elif worker.defaults or secret_default:
                    answer = question.get_default()
                else:
                    answer = unsafe_prompt(
                        [question.get_questionary_structure()],
                        answers={name: question.get_default()},
                    )[name]
            except _AuthoredAnswerMessage as error:
                raise ScafAnswerError(
                    f"{label}: invalid answer (expected {expected}): {error.message}"
                ) from None
            except Exception:
                raise ScafAnswerError(
                    f"{label}: invalid answer (expected {expected})"
                ) from None
            if answer is MISSING:
                raise ScafAnswerError(f"{label} is required")
            answers.user[name] = answer
        worker.answers = answers
        return {
            name: value
            for name, value in answers.user.items()
            if name not in answers.hidden
        }

    def render_without_tasks(
        self, worker: Worker, *, parent: bool = False
    ) -> tuple[str, ...]:
        """Render resolved data and return the logical paths of rendered files."""
        self.require_supported_version()
        self._validate_question_checkout(worker)
        has_parent_files = True
        if parent:
            if worker.template.subdirectory != "template":
                raise ScafValidationError("Parent _subdirectory must be 'template'.")
            checkout = worker.template.local_abspath
            copy_root = checkout / "template"
            has_parent_files = _validate_copy_root(
                checkout, copy_root, allow_missing=True
            )
            # Pin both cached properties so custom Jinja delimiters cannot
            # reinterpret the literal copy root or the reserved answers path.
            worker.template_copy_root = copy_root
            worker.answers_relpath = (
                worker.answers_file or worker.template.answers_relpath
            )
            _configure_parent_environment(worker.jinja_env, worker.data.get("scaf"))
        self.collect_answers(worker, resolved=True)
        if not has_parent_files:
            return ()
        copy_root = worker.template_copy_root
        if not parent:  # The parent copy root is fixed and already validated.
            try:
                _validate_copy_root(worker.template.local_abspath, copy_root)
            except ScafValidationError:
                raise ScafValidationError(
                    f"Invalid template subdirectory {worker.template.subdirectory!r}: "
                    "expected a directory within the template checkout without symlink ancestors."
                ) from None
        parent_paths = _parent_render_paths(worker, copy_root) if parent else None

        # Copier checks existing bytes before writing, so validate the destination
        # before even asking it whether this path may be rendered.
        destination = worker.dst_path.absolute()
        render_allowed = worker._render_allowed
        solve_conflict = worker._solve_render_conflict
        render_path = worker._render_path
        render_file = worker._render_file
        rendered_prefixes: dict[str, tuple[str, Path]] = {}
        file_sources: dict[Path, Path] = {}
        active_source = Path(".")

        def checked_render_path(source: Path) -> Path | None:
            nonlocal active_source
            active_source = Path("template") / source if parent else source
            output = (
                parent_paths.get(source)
                if parent_paths is not None
                else render_path(source)
            )
            if output is None or output == Path(".") or worker.match_exclude(output):
                return output
            normalized = _normalize_rendered_path(output, active_source)
            prefix = ""
            for part in normalized.split("/"):
                prefix = f"{prefix}/{part}" if prefix else part
                earlier, earlier_source = rendered_prefixes.setdefault(
                    path_key(prefix), (prefix, active_source)
                )
                if prefix != earlier and next(
                    case_alias_groups((earlier, prefix)), None
                ):
                    # Report authored names, not answers interpolated into output paths.
                    raise ScafConflictError(
                        "Rendered paths collide ignoring case and Unicode normalization: sources "
                        f"{earlier_source.as_posix()!r} and {active_source.as_posix()!r}."
                    )
            return output

        def checked_render_allowed(path: Path, **kwargs: object) -> bool:
            label = f"Invalid rendered path for {active_source.as_posix()!r}"
            if kwargs.get("is_symlink", False):
                if worker.match_exclude(path):
                    return False
                raise ScafValidationError(f"{label}: symlink output is not supported.")
            is_dir = kwargs.get("is_dir", False)
            try:
                if is_dir and path == Path("."):
                    facts = inspect_managed_path(destination.parent, destination.name)
                else:
                    facts = inspect_managed_path(destination, path.as_posix())
            except ScafValidationError:
                raise ScafValidationError(
                    f"{label}: unsafe destination path."
                ) from None
            expected = "directory" if is_dir else "regular"
            if facts.kind not in {"missing", expected}:
                raise ScafValidationError(
                    f"{label}: expected {expected}, found {facts.kind}."
                )
            if not is_dir and not worker.match_exclude(path):
                earlier = file_sources.setdefault(path, active_source)
                if earlier != active_source:
                    reject_conflict(path)
            if facts.kind == "regular" and facts.path.read_bytes() == kwargs.get(
                "expected_contents", b""
            ):
                return False
            return render_allowed(path, **kwargs)

        def reject_conflict(path: Path) -> bool:
            earlier = file_sources[path]
            raise ScafValidationError(
                f"Multiple source entries {earlier.as_posix()!r} and "
                f"{active_source.as_posix()!r} render to the same path."
            )

        def render_parent_file(source: Path) -> None:
            try:
                render_file(source)
            except UnicodeDecodeError as error:
                path = source.relative_to(worker.template.local_abspath).as_posix()
                raise ScafTemplateError(
                    f"Template '{path}' is not valid UTF-8."
                ) from error

        worker._render_allowed = checked_render_allowed
        worker._solve_render_conflict = reject_conflict
        worker._render_path = checked_render_path
        if parent_paths is not None:
            worker._render_file = render_parent_file
        try:
            worker._render_folder(copy_root)
        finally:
            worker._solve_render_conflict = solve_conflict
            worker._render_allowed = render_allowed
            worker._render_path = render_path
            if parent_paths is not None:
                worker._render_file = render_file
        return tuple(path.as_posix() for path in file_sources)

    def parent_answer_context(
        self, worker: Worker
    ) -> tuple[frozenset[str], Mapping[str, object]]:
        # Copier omits hidden answers from storage, not from its render context.
        names = frozenset(worker.template.questions_data)
        answers = worker.answers.combined
        return names, {name: value for name, value in answers.items() if name in names}

    def answer_environment(self, worker: Worker) -> Environment:
        self.require_supported_version()
        environment = worker.jinja_env.overlay(undefined=StrictUndefined)
        if self._child_name is None:
            # Mappings share parent filters, but not the render-only scaf context.
            register_builtin_filters(environment)
        return environment

    def secret_questions(self, worker: Worker) -> frozenset[str]:
        self.require_supported_version()
        return frozenset(worker.template.secret_questions)

    def finalize_tasks(self, worker: Worker) -> tuple[DeferredTask, ...]:
        self.require_supported_version()
        self._validate_tasks(worker)
        result: list[DeferredTask] = []
        for index, task in enumerate(worker.template.tasks, start=1):
            authored = task.cmd if isinstance(task.cmd, str) else tuple(task.cmd)
            try:
                if isinstance(authored, str):
                    command: str | tuple[str, ...] = worker._render_string(authored)
                else:
                    command = tuple(worker._render_string(part) for part in authored)
            except Exception as error:
                raise ScafTemplateError(
                    f"Parent task {index} ({authored!r}) could not render ({type(error).__name__})."
                ) from None
            result.append(DeferredTask(command, dict(task.extra_env), authored))
        return tuple(result)

    @staticmethod
    @contextmanager
    def translate_errors(
        *, confine_config: bool = False, quiet_config: bool = False
    ) -> Iterator[None]:
        Copier81Compatibility.require_supported_version()
        # Copier reads config lazily. Apply Compose include rules only while a
        # Compose Worker loads questions or renders, not for native copy.
        original = template.load_template_config
        if confine_config:
            template.load_template_config = partial(
                _load_confined_config, quiet=quiet_config
            )
        try:
            yield
        except ScafError:
            raise
        except KeyboardInterrupt as error:  # includes CopierAnswersInterrupt
            raise ScafTemplateError("Execution stopped by user") from error
        except (UserMessageError, UnsafeTemplateError) as error:
            raise ScafTemplateError("\n".join(map(str, error.args))) from error
        finally:
            if confine_config:
                template.load_template_config = original
