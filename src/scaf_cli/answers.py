from collections.abc import Iterator, Mapping

from jinja2 import Environment, TemplateError, Undefined, meta

from .errors import ScafAnswerError, ScafError


def _uses_jinja(value: object, environment: Environment) -> bool:
    return isinstance(value, str) and any(
        marker in value
        for marker in (
            environment.variable_start_string,
            environment.block_start_string,
            environment.comment_start_string,
        )
    )


def _referenced_variables(
    label: str, source: str, environment: Environment
) -> set[str]:
    try:
        ast = environment.parse(source)
        # A parent answer can shadow an environment global (e.g. range).
        # Include those names in the analysis so secret shadowing is tracked.
        introspection = environment.overlay()
        introspection.globals = {}
        ast.set_environment(introspection)
        return meta.find_undeclared_variables(ast)
    except TemplateError as error:
        raise ScafAnswerError(f"{label} has invalid Jinja: {error.message}") from error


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


def evaluate_answer_mapping(
    child_name: str,
    mapping: Mapping[str, object],
    parent_answers: Mapping[str, object],
    environment: Environment,
) -> Mapping[str, object]:
    allowed = parent_answers.keys() | environment.globals.keys()
    result: dict[str, object] = {}
    for name, value in mapping.items():
        if not _uses_jinja(value, environment):
            result[name] = value
            continue
        label = f"Child {child_name!r} answer {name!r}"
        try:
            unknown = _referenced_variables(label, value, environment) - allowed
            if unknown:
                names = ", ".join(sorted(unknown))
                raise ScafAnswerError(f"{label} uses unknown variables: {names}")
            source = _exact_expression(value, environment)
            if source is not None:
                expression = environment.compile_expression(
                    source, undefined_to_none=False
                )
                evaluated = expression(**parent_answers)
            else:
                evaluated = environment.from_string(value).render(**parent_answers)
            # Lazy select/map filters may raise only when consumed here.
            result[name] = storable_value(label, evaluated)
        except ScafError:
            raise
        except Exception as error:
            raise ScafAnswerError(
                f"{label} failed: {type(error).__name__}: {error}"
            ) from error
    return result


def mapped_secret_questions(
    child_name: str,
    mapping: Mapping[str, object],
    parent_secret: frozenset[str],
    environment: Environment,
) -> frozenset[str]:
    if not parent_secret:
        return frozenset()
    return frozenset(
        name
        for name, value in mapping.items()
        if _uses_jinja(value, environment)
        and parent_secret
        & _referenced_variables(
            f"Child {child_name!r} answer {name!r}", value, environment
        )
    )


def storable_value(label: str, value: object) -> object:
    """Return a YAML-safe copy, or raise ScafAnswerError."""
    if isinstance(value, Undefined):
        raise ScafAnswerError(f"{label} is undefined")
    if isinstance(value, str):
        # PyYAML does not represent string subclasses such as Markup.
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Mapping):
        items = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ScafAnswerError(f"{label} has a non-string key: {key!r}")
            items[str(key)] = storable_value(label, item)
        return items
    if isinstance(value, (list, tuple, range, Iterator)):
        return [storable_value(label, item) for item in value]
    raise ScafAnswerError(
        f"{label} returned {type(value).__name__}, which cannot be stored as an answer"
    )


def storable_answers(
    answers: Mapping[str, object], secret: frozenset[str]
) -> dict[str, object]:
    return {
        name: storable_value(f"Answer {name!r}", value)
        for name, value in answers.items()
        if name not in secret
    }
