import re
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

import yaml
from yaml.constructor import ConstructorError
from yaml.error import Mark
from yaml.nodes import MappingNode

from .errors import ScafError, ScafValidationError
from .paths import RootGlob, normalize_relative_path, reserved_project_namespace
from .versioning import require_minimum_version

TOP_LEVEL_FIELDS = {"_min_scaf_version", "dependencies", "compose"}
DEPENDENCY_FIELDS = {"name", "repo", "ref", "answers", "exclude", "suppress", "context"}
RENDER_FIELDS = {"strategy"}
CONCAT_FIELDS = {"strategy", "sources", "separator", "dedupe_lines", "header"}
PREFER_FIELDS = {"strategy", "source"}

_CHILD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class _DuplicateYamlKey(ConstructorError):
    pass


class _RecursiveYamlAlias(ValueError):
    pass


def yaml_error_position(error: Exception) -> str:
    for attribute in ("problem_mark", "context_mark"):
        mark = getattr(error, attribute, None)
        if isinstance(mark, Mark):
            return f":{mark.line + 1}:{mark.column + 1}"
    return ""


def yaml_error_detail(error: Exception) -> str:
    """Describe a YAML error without quoting any input."""
    if isinstance(error, _RecursiveYamlAlias):
        return "Recursive YAML alias"
    if isinstance(error, _DuplicateYamlKey):
        return "Duplicate YAML key"
    return f"invalid YAML ({type(error).__name__})"


def _check_yaml_cycles(value: object, active: set[int], seen: set[int]) -> None:
    if not isinstance(value, (dict, list, tuple, set)) or id(value) in seen:
        return
    if id(value) in active:
        raise _RecursiveYamlAlias("Recursive YAML alias")
    active.add(id(value))
    for child in value.values() if isinstance(value, dict) else value:
        _check_yaml_cycles(child, active, seen)
    active.remove(id(value))
    seen.add(id(value))


class ManifestLoader(yaml.SafeLoader):
    def __init__(self, stream: str):
        super().__init__(stream)
        self._checked_mappings: set[MappingNode] = set()

    def flatten_mapping(self, node: MappingNode) -> None:
        # Check locally declared keys before SafeLoader expands YAML merges.
        # A merge source may be revisited after it has already been flattened.
        if node not in self._checked_mappings:
            self._checked_mappings.add(node)
            seen = set()
            for key_node, _ in node.value:
                is_merge = key_node.tag == "tag:yaml.org,2002:merge"
                if is_merge or key_node.tag == "tag:yaml.org,2002:value":
                    key = self.construct_scalar(key_node)
                else:
                    key = self.construct_object(key_node)
                if not isinstance(key, Hashable):
                    raise ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        "found unhashable key",
                        key_node.start_mark,
                    )
                # The merge directive is distinct from a quoted string key '<<'.
                entry = (is_merge, key)
                if entry in seen:
                    raise _DuplicateYamlKey(
                        "while constructing a mapping",
                        node.start_mark,
                        "Duplicate YAML key",
                        key_node.start_mark,
                    )
                seen.add(entry)
        super().flatten_mapping(node)


def load_strict_yaml(text: str) -> object:
    # ManifestLoader subclasses SafeLoader and adds no unsafe constructors.
    decoded = yaml.load(text, Loader=ManifestLoader)  # nosec B506
    _check_yaml_cycles(decoded, set(), set())
    return decoded


@dataclass(frozen=True)
class DependencySpec:
    name: str
    repo: str
    ref: str | None
    answers: Mapping[str, object]
    exclude: tuple[RootGlob, ...]
    suppress: tuple[RootGlob, ...]
    context: tuple[RootGlob, ...]


@dataclass(frozen=True)
class RenderRule:
    strategy: Literal["render"] = "render"


@dataclass(frozen=True)
class ConcatRule:
    sources: tuple[str, ...]
    separator: str = "\n\n"
    dedupe_lines: bool = False
    header: str | None = None
    strategy: Literal["concat"] = "concat"


@dataclass(frozen=True)
class PreferRule:
    source: str
    strategy: Literal["prefer"] = "prefer"


ComposeRule = RenderRule | ConcatRule | PreferRule


@dataclass(frozen=True)
class ComposeManifest:
    minimum_scaf_version: str | None
    dependencies: tuple[DependencySpec, ...]
    compose: Mapping[str, ComposeRule]


def _mapping(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        raise ScafValidationError(f"{field} must be a mapping")
    return value


def _list(value: object, field: str) -> list:
    if not isinstance(value, list):
        raise ScafValidationError(f"{field} must be a list")
    return value


def _check_fields(data: Mapping, permitted: set[str], section: str) -> None:
    for key in data:
        if key not in permitted:
            raise ScafValidationError(f"Unknown {section} field {key!r}")


def _nonempty_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ScafValidationError(f"{field} must be a non-empty string")
    return value


def _parse_dependency(value: object) -> DependencySpec:
    data = _mapping(value, "dependency")
    _check_fields(data, DEPENDENCY_FIELDS, "dependency")
    name = data.get("name")
    if not isinstance(name, str) or not _CHILD_NAME.fullmatch(name):
        raise ScafValidationError(f"Invalid dependency name {name!r}")
    if name.casefold() == "parent" or hasattr(dict, name):
        raise ScafValidationError(f"Dependency uses reserved child name {name!r}")

    repo = _nonempty_string(data.get("repo"), f"dependency {name!r} repo")
    ref = (
        _nonempty_string(data["ref"], f"dependency {name!r} ref")
        if "ref" in data
        else None
    )
    answers_field = f"dependency {name!r} answers"
    answers = _mapping(data.get("answers", {}), answers_field)
    if any(not isinstance(key, str) for key in answers):
        raise ScafValidationError(f"{answers_field} must have string keys")

    def globs(key: str) -> tuple[RootGlob, ...]:
        field = f"dependency {name!r} {key}"
        return tuple(
            RootGlob.parse(raw, field) for raw in _list(data.get(key, []), field)
        )

    return DependencySpec(
        name=name,
        repo=repo,
        ref=ref,
        answers=MappingProxyType(answers),
        exclude=globs("exclude"),
        suppress=globs("suppress"),
        context=globs("context"),
    )


def _parse_rule(value: object, path: str, children: set[str]) -> ComposeRule:
    label = f"compose rule for {path!r}"
    data = _mapping(value, label)
    strategy = data.get("strategy")

    def child(raw: object, key: str) -> str:
        name = _nonempty_string(raw, f"{label} {key}")
        if name not in children:
            raise ScafValidationError(f"{label} references unknown child {name!r}")
        return name

    if strategy == "render":
        _check_fields(data, RENDER_FIELDS, "render")
        return RenderRule()
    if strategy == "prefer":
        _check_fields(data, PREFER_FIELDS, "prefer")
        return PreferRule(source=child(data.get("source"), "source"))
    if strategy == "concat":
        _check_fields(data, CONCAT_FIELDS, "concat")
        sources = _list(data.get("sources"), f"{label} sources")
        if not sources:
            raise ScafValidationError(f"{label} sources must not be empty")
        separator = data.get("separator", "\n\n")
        dedupe_lines = data.get("dedupe_lines", False)
        header = data.get("header")
        if not isinstance(separator, str):
            raise ScafValidationError(f"{label} separator must be a string")
        if not isinstance(dedupe_lines, bool):
            raise ScafValidationError(f"{label} dedupe_lines must be a boolean")
        if header is not None and not isinstance(header, str):
            raise ScafValidationError(f"{label} header must be a string or null")
        for field, text in (("separator", separator), ("header", header)):
            if text is not None:
                try:
                    text.encode("utf-8")
                except UnicodeEncodeError as error:
                    raise ScafValidationError(
                        f"{label} {field} must be valid UTF-8 text"
                    ) from error
        return ConcatRule(
            sources=tuple(child(raw, "sources") for raw in sources),
            separator=separator,
            dedupe_lines=dedupe_lines,
            header=header,
        )
    raise ScafValidationError(f"Unknown compose strategy {strategy!r} for {path!r}")


def parse_manifest(
    text: str, current_version: str, *, location: Path | str = "scaf.yaml"
) -> ComposeManifest:
    try:
        decoded = load_strict_yaml(text)
    except ScafError:
        raise
    except RecursionError:
        raise ScafValidationError(f"{location}: YAML nesting is too deep") from None
    except Exception as error:
        # PyYAML constructors can raise ordinary exceptions that quote scalars.
        raise ScafValidationError(
            f"{location}{yaml_error_position(error)}: {yaml_error_detail(error)}"
        ) from None
    data = _mapping(decoded, "scaf.yaml")

    minimum = data.get("_min_scaf_version")
    if "_min_scaf_version" in data and not isinstance(minimum, str):
        raise ScafValidationError("_min_scaf_version must be a SemVer 2.0.0 string")
    require_minimum_version(minimum, current_version)
    _check_fields(data, TOP_LEVEL_FIELDS, "scaf.yaml")

    dependencies = []
    folded_names = set()
    for value in _list(data.get("dependencies", []), "dependencies"):
        dependency = _parse_dependency(value)
        name = dependency.name.casefold()
        if name in folded_names:
            raise ScafValidationError(f"Duplicate dependency name {dependency.name!r}")
        folded_names.add(name)
        dependencies.append(dependency)

    children = {dependency.name for dependency in dependencies}
    compose = {}
    for raw, value in _mapping(data.get("compose", {}), "compose").items():
        path = normalize_relative_path(raw, "compose path")
        if "*" in path or "?" in path:
            raise ScafValidationError(f"Compose key must be a literal path: {raw!r}")
        if reserved := reserved_project_namespace(path):
            raise ScafValidationError(
                f"Compose path targets reserved {reserved} metadata: {raw!r}"
            )
        if path in compose:
            raise ScafValidationError(f"Duplicate compose path {path!r}")
        compose[path] = _parse_rule(value, path, children)

    return ComposeManifest(minimum, tuple(dependencies), MappingProxyType(compose))


def load_manifest(root: Path, current_version: str) -> ComposeManifest:
    path = root / "scaf.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ScafValidationError(
            f"Cannot read {path}: {type(error).__name__}"
        ) from error
    return parse_manifest(text, current_version, location=path)
