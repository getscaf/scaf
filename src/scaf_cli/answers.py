from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime

from jinja2 import Environment, TemplateError, Undefined, meta, nodes

from .errors import ScafAnswerError, ScafError


def _uses_jinja(value: object, environment: Environment) -> bool:
    if not isinstance(value, str):
        return False
    if any(
        marker in value
        for marker in (
            environment.variable_start_string,
            environment.block_start_string,
            environment.comment_start_string,
        )
    ):
        return True
    prefixes = (environment.line_statement_prefix, environment.line_comment_prefix)
    return any(prefix is not None and prefix in value for prefix in prefixes) and any(
        kind in {"linestatement_begin", "linecomment_begin"}
        for _, kind, _ in environment.lex(value)
    )


def _mapping_references(
    label: str, value: object, environment: Environment
) -> tuple[set[str], bool] | None:
    try:
        if not _uses_jinja(value, environment):
            return None
        ast = environment.parse(value)
        # A parent answer can shadow an environment global (e.g. range).
        # Include those names in the analysis so secret shadowing is tracked.
        introspection = environment.overlay()
        introspection.globals = {}
        ast.set_environment(introspection)
        loads_template = (
            next(
                ast.find_all(
                    (nodes.Include, nodes.Import, nodes.FromImport, nodes.Extends)
                ),
                None,
            )
            is not None
        )
        return meta.find_undeclared_variables(ast), loads_template
    except TemplateError as error:
        raise ScafAnswerError(
            f"{label} has invalid Jinja ({type(error).__name__})."
        ) from error


def _exact_expression(source: str, environment: Environment) -> str | None:
    if not source.startswith(environment.variable_start_string) or not source.endswith(
        environment.variable_end_string
    ):
        return None
    # Even if Jinja strips whitespace or comments, only a single variable tag
    # qualifies for typed evaluation. The lexer respects the parent's delimiters.
    tokens = list(environment.lex(source))
    if (
        len(tokens) < 2
        or tokens[0][1] != "variable_begin"
        or tokens[-1][1] != "variable_end"
        or any(kind == "variable_end" for _, kind, _ in tokens[1:-1])
    ):
        return None
    return "".join(text for _, _, text in tokens[1:-1])


@dataclass(frozen=True)
class MappedAnswers:
    values: Mapping[str, object]
    typed_names: frozenset[str]


def evaluate_answer_mapping(
    child_name: str,
    mapping: Mapping[str, object],
    parent_answers: Mapping[str, object],
    environment: Environment,
    *,
    parent_question_names: frozenset[str] = frozenset(),
) -> MappedAnswers:
    allowed = parent_question_names | parent_answers.keys() | environment.globals.keys()
    result: dict[str, object] = {}
    typed_names = set()
    for name, value in mapping.items():
        label = f"Child {child_name!r} answer {name!r}"
        try:
            references = _mapping_references(label, value, environment)
            if references is None:
                result[name] = value
                continue
            names, _ = references
            unknown = names - allowed
            if unknown:
                unknown_names = ", ".join(sorted(unknown))
                raise ScafAnswerError(
                    f"{label} uses unknown variables: {unknown_names}"
                )
            source = _exact_expression(value, environment)
            if source is not None:
                expression = environment.compile_expression(
                    source, undefined_to_none=False
                )
                evaluated = expression(**parent_answers)
                typed_names.add(name)
            else:
                evaluated = environment.from_string(value).render(**parent_answers)
            # Lazy select/map filters may raise only when consumed here.
            result[name] = storable_value(label, evaluated)
        except ScafAnswerError:
            raise
        except ScafError as error:
            raise ScafAnswerError(f"{label} failed: {error}") from error
        except Exception as error:
            raise ScafAnswerError(
                f"{label} failed ({type(error).__name__})."
            ) from error
    return MappedAnswers(result, frozenset(typed_names))


def mapped_secret_questions(
    child_name: str,
    mapping: Mapping[str, object],
    parent_secret: frozenset[str],
    environment: Environment,
) -> frozenset[str]:
    if not parent_secret:
        return frozenset()
    derived = set()
    for name, value in mapping.items():
        references = _mapping_references(
            f"Child {child_name!r} answer {name!r}", value, environment
        )
        if references is not None:
            names, loads_template = references
            # Loaded templates can reference parent secrets outside the inline AST.
            if loads_template or parent_secret & names:
                derived.add(name)
    return frozenset(derived)


def storable_value(label: str, value: object) -> object:
    """Return a YAML-safe copy, or raise ScafAnswerError."""
    if isinstance(value, Undefined):
        raise ScafAnswerError(f"{label} is undefined")
    if isinstance(value, str):
        # PyYAML does not represent string subclasses such as Markup.
        return str(value)
    if (
        value is None
        or isinstance(value, (bool, int, float))
        or type(value) in (bytes, date, datetime)
    ):
        return value
    if isinstance(value, Mapping):
        items = {}
        for key, item in value.items():
            if isinstance(key, str):
                key = str(key)
            elif key is not None and type(key) not in (
                bool,
                int,
                float,
                bytes,
                date,
                datetime,
            ):
                # SafeDumper represents these built-in scalar types without custom tags.
                raise ScafAnswerError(
                    f"{label} has a key that cannot be stored as a YAML scalar."
                )
            items[key] = storable_value(label, item)
        return items
    if isinstance(value, (list, tuple, range, Iterator)):
        return [storable_value(label, item) for item in value]
    raise ScafAnswerError(
        f"{label} returned {type(value).__name__}, which cannot be stored as an answer"
    )


def storable_answers(
    answers: Mapping[str, object], secret: frozenset[str], *, owner: str = "Parent"
) -> dict[str, object]:
    if any(not isinstance(name, str) for name in answers):
        raise ScafAnswerError("Answer names must be strings.")
    stored = {}
    for name, value in answers.items():
        if name in secret:
            continue
        label = f"{owner} answer {name!r}"
        try:
            stored[str(name)] = storable_value(label, value)
        except RecursionError:
            raise ScafAnswerError(
                f"{label} cannot be stored: recursive or too deeply nested"
            ) from None
    return stored
