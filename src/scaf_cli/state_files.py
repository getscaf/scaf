import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from math import isnan
from pathlib import Path
from typing import Literal

import yaml

from .errors import ScafValidationError
from .inventory import FileRecord
from .managed_paths import normalized_file_mode
from .manifest import (
    ComposeManifest,
    ConcatRule,
    PreferRule,
    load_strict_yaml,
    parse_manifest,
    yaml_error_detail,
    yaml_error_position,
)
from .ownership import Owner
from .paths import normalize_relative_path, path_key, reserved_project_namespace
from .project_lock import require_project_lock
from .sources import VALID_REQUEST_KINDS, ResolvedSource, release_tag_version
from .version import __version__


def _yaml_key(value: object) -> tuple[type, object]:
    # SafeLoader mapping keys and set members are hashable YAML scalars.
    kind = type(value)
    if kind is datetime:
        # Python compares aware datetimes by instant, losing the stored offset.
        return kind, value.isoformat()
    # NaN needs a stable key because Python deliberately makes it unequal to itself.
    return kind, None if kind is float and isnan(value) else value


def yaml_values_equal(left: object, right: object) -> bool:
    """Compare decoded state, including SafeLoader's non-JSON values."""
    kind = type(left)
    if kind is not type(right):
        return False
    if kind is dict:
        right_by_key = {_yaml_key(key): value for key, value in right.items()}
        return len(left) == len(right) and all(
            (key := _yaml_key(raw_key)) in right_by_key
            and yaml_values_equal(value, right_by_key[key])
            for raw_key, value in left.items()
        )
    if kind in (list, tuple):
        return len(left) == len(right) and all(
            yaml_values_equal(a, b) for a, b in zip(left, right)
        )
    if kind is set:
        return set(map(_yaml_key, left)) == set(map(_yaml_key, right))
    return _yaml_key(left) == _yaml_key(right)


_SCHEMA_VERSION = 1
_OWNER_KINDS = ("parent", "child", "render", "concat", "prefer")
_CLASSIFICATION_KINDS = ("excluded", "suppressed")


@dataclass(frozen=True)
class ManagedFileState:
    path: str
    owner: str
    sources: tuple[str, ...]
    sha256: str
    mode: int
    executable: bool
    kind: Literal["text", "binary"]


@dataclass(frozen=True)
class ProjectState:
    manifest: Mapping[str, object]
    lock: Mapping[str, object]
    answers: Mapping[str, Mapping[str, object]]
    files: tuple[ManagedFileState, ...]


def managed_state_path(raw: str) -> str:
    path = normalize_relative_path(raw, "managed path")
    if reserved := reserved_project_namespace(path):
        raise ScafValidationError(
            f"Managed path {raw!r} targets reserved {reserved} metadata"
        )
    return path


def _manifest_snapshot(
    manifest: ComposeManifest,
    parent: ResolvedSource,
    children: Mapping[str, ResolvedSource],
    classifications: Mapping[str, Mapping[str, tuple[str, ...]]],
) -> dict:
    snapshot = {
        "schema_version": _SCHEMA_VERSION,
        "parent": {"repo": parent.locator, "requested_ref": parent.requested_ref},
    }
    if manifest.minimum_scaf_version is not None:
        snapshot["_min_scaf_version"] = manifest.minimum_scaf_version
    dependencies = []
    for child in manifest.dependencies:
        dependency = {"name": child.name, "repo": children[child.name].locator}
        if child.ref is not None:
            dependency["ref"] = child.ref
        dependency.update(
            answers=dict(sorted(child.answers.items())),
            exclude=[glob.raw for glob in child.exclude],
            suppress=[glob.raw for glob in child.suppress],
            context=[glob.raw for glob in child.context],
        )
        dependencies.append(dependency)
    snapshot["dependencies"] = dependencies
    snapshot["classifications"] = {
        child.name: {
            kind: sorted(classifications[child.name][kind])
            for kind in _CLASSIFICATION_KINDS
        }
        for child in manifest.dependencies
    }
    compose = {}
    for path, rule in sorted(manifest.compose.items()):
        fields = {"strategy": rule.strategy}
        if isinstance(rule, ConcatRule):
            fields.update(
                sources=list(rule.sources),
                separator=rule.separator,
                dedupe_lines=rule.dedupe_lines,
                header=rule.header,
            )
        elif isinstance(rule, PreferRule):
            fields["source"] = rule.source
        compose[path] = fields
    snapshot["compose"] = compose
    return snapshot


def _source_lock(source: ResolvedSource, *, repo: str | None = None) -> dict:
    return {
        "repo": source.resolved_locator if repo is None else repo,
        "requested_ref": source.requested_ref,
        "selector_kind": source.selector_kind,
        "selected_ref": source.selected_ref,
        "commit": source.commit,
    }


def build_project_state(
    manifest: ComposeManifest,
    parent: ResolvedSource,
    children: Mapping[str, ResolvedSource],
    answers: Mapping[str, Mapping[str, object]],
    ownership: Mapping[str, Owner],
    files: Mapping[str, FileRecord],
    *,
    classifications: Mapping[str, Mapping[str, tuple[str, ...]]],
) -> ProjectState:
    """Snapshot accepted inventories; `answers` must already exclude all secrets."""
    managed = []
    for path, record in sorted(files.items()):
        owner = ownership[path]
        mode = normalized_file_mode(record.mode)
        managed.append(
            ManagedFileState(
                path=managed_state_path(path),
                owner=owner.kind,
                sources=tuple(name for name in owner.sources if name != "parent"),
                sha256=hashlib.sha256(record.content).hexdigest(),
                mode=mode,
                executable=mode == 0o755,
                kind=record.kind,
            )
        )
    return ProjectState(
        manifest=_manifest_snapshot(manifest, parent, children, classifications),
        lock={
            "schema_version": _SCHEMA_VERSION,
            "parent": _source_lock(
                parent,
                repo=parent.locator if parent.locator.startswith("git+") else None,
            ),
            "children": {
                name: _source_lock(source) for name, source in sorted(children.items())
            },
        },
        answers={
            name: dict(sorted(values.items()))
            for name, values in sorted(answers.items())
        },
        files=tuple(managed),
    )


def serialize_project_state(state: ProjectState) -> dict[str, bytes]:
    """Encode state files by path relative to the metadata directory."""

    def encode_yaml(data: Mapping[str, object]) -> bytes:
        return yaml.safe_dump(dict(data), sort_keys=False).encode("utf-8")

    files = {
        "manifest.yml": encode_yaml(state.manifest),
        "lock.yml": encode_yaml(state.lock),
    }
    for name, values in sorted(state.answers.items()):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ScafValidationError(f"Invalid answer file name {name!r}")
        files[f"answers/{name}.yml"] = encode_yaml(values)
    payload = {
        "schema_version": _SCHEMA_VERSION,
        "files": [
            asdict(record) for record in sorted(state.files, key=lambda row: row.path)
        ],
    }
    files["state.json"] = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    return files


def write_project_state(project_root: Path, state: ProjectState) -> None:
    """Write metadata into a fresh candidate, not an existing project."""
    files = serialize_project_state(state)
    metadata = project_root / ".scaf"
    metadata.mkdir()
    (metadata / "answers").mkdir()
    for name, content in files.items():
        (metadata / name).write_bytes(content)


def _load_mapping(
    read: Callable[[str], str], name: str, *, versioned: bool = True
) -> dict:
    text = read(name)
    try:
        if name.endswith(".json"):
            data = json.loads(text)
        else:
            data = load_strict_yaml(text)
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as error:
        raise ScafValidationError(f"Invalid .scaf/{name}: {error}") from error
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        raise ScafValidationError(
            f"Invalid .scaf/{name}: expected a mapping with string keys"
        )
    if versioned:
        version = data.get("schema_version")
        if not is_integer(version) or version != _SCHEMA_VERSION:
            raise ScafValidationError(
                f"Unsupported schema_version {version!r} in .scaf/{name}"
            )
    return data


def is_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_git_tag_name(name: str) -> bool:
    # Check refs/tags/<name> without normalizing: the lock must record the
    # exact Git spelling, even when the version parser accepts another spelling.
    return (
        name != "@"
        and not name.startswith("-")
        and not name.endswith(".")
        and ".." not in name
        and "@{" not in name
        and not any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 or char in "~^:?*[\\"
            for char in name
        )
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in name.split("/")
        )
    )


def _validate_source(data: object, label: str, *, locked: bool = False) -> None:
    def nonempty(value: object) -> bool:
        return isinstance(value, str) and bool(value)

    if not isinstance(data, dict) or not nonempty(data.get("repo")):
        raise ScafValidationError(f"Invalid repo in {label}")
    requested = data.get("requested_ref")
    if "requested_ref" not in data or (
        requested is not None and not nonempty(requested)
    ):
        raise ScafValidationError(f"Invalid requested_ref in {label}")
    if locked:
        kind = data.get("selector_kind")
        if (
            not isinstance(kind, str)
            or kind not in VALID_REQUEST_KINDS
            or (kind == "omitted") != (requested is None)
        ):
            raise ScafValidationError(f"Invalid selector_kind in {label}")
        selected = data.get("selected_ref")
        if not nonempty(selected) or (
            kind == "omitted"
            and selected != "HEAD"
            and (
                not _is_git_tag_name(selected) or release_tag_version(selected) is None
            )
        ):
            raise ScafValidationError(f"Invalid selected_ref in {label}")
        commit = data.get("commit")
        if not isinstance(commit, str) or not re.fullmatch(
            r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit
        ):
            raise ScafValidationError(f"Invalid commit in {label}")


def _load_files(read: Callable[[str], str]) -> tuple[ManagedFileState, ...]:
    files = _load_mapping(read, "state.json").get("files")
    if not isinstance(files, list):
        raise ScafValidationError("Invalid files list in .scaf/state.json")
    managed = []
    paths = set()
    for row in files:
        if not isinstance(row, dict):
            raise ScafValidationError("Expected file entry mapping in .scaf/state.json")
        path = managed_state_path(row.get("path"))
        folded = path_key(path)
        if folded in paths:
            raise ScafValidationError(
                f"Duplicate managed path {path!r} in .scaf/state.json"
            )
        paths.add(folded)
        owner, sources, digest = row.get("owner"), row.get("sources"), row.get("sha256")
        mode, executable, kind = row.get("mode"), row.get("executable"), row.get("kind")
        invalid = None
        if owner not in _OWNER_KINDS:
            invalid = "owner"
        elif not isinstance(sources, list) or not all(
            isinstance(name, str) for name in sources
        ):
            invalid = "sources"
        elif not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            invalid = "sha256"
        elif not is_integer(mode) or not 0 <= mode <= 0o7777:
            invalid = "mode"
        elif not isinstance(executable, bool) or executable != bool(mode & 0o111):
            invalid = "executable"
        elif kind not in ("text", "binary"):
            invalid = "kind"
        if invalid:
            raise ScafValidationError(
                f"Invalid {invalid} for managed path {path!r} in .scaf/state.json"
            )
        # Older state recorded all permissions and flagged any execute bit.
        mode = normalized_file_mode(mode)
        managed.append(
            ManagedFileState(
                path, owner, tuple(sources), digest, mode, mode == 0o755, kind
            )
        )
    for record in managed:
        parts = path_key(record.path).split("/")
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index])
            if prefix in paths:
                raise ScafValidationError(
                    f"Managed path {record.path!r} has file ancestor {prefix!r} in .scaf/state.json"
                )
    return tuple(sorted(managed, key=lambda row: row.path))


def _validate_classifications(data: object, names: set[str]) -> None:
    if not isinstance(data, dict) or data.keys() != names:
        raise ScafValidationError("Invalid classifications in .scaf/manifest.yml")
    for child in data.values():
        if not isinstance(child, dict) or child.keys() != set(_CLASSIFICATION_KINDS):
            raise ScafValidationError("Invalid classifications in .scaf/manifest.yml")
        for paths in child.values():
            if (
                not isinstance(paths, list)
                or any(
                    normalize_relative_path(path, "classified path") != path
                    for path in paths
                )
                or len(set(paths)) != len(paths)
            ):
                raise ScafValidationError(
                    "Invalid classified paths in .scaf/manifest.yml"
                )


def deserialize_project_state(read: Callable[[str], str]) -> ProjectState:
    """Decode state using a reader for paths relative to the metadata directory."""
    manifest = _load_mapping(read, "manifest.yml")
    _validate_source(manifest.get("parent"), ".scaf/manifest.yml parent")
    # Revalidate dependency names, glob fields, and compose paths with the
    # same parser as scaf.yaml, excluding the snapshot envelope.
    manifest_body = {
        key: value
        for key, value in manifest.items()
        if key not in {"schema_version", "parent", "classifications"}
    }
    try:
        parsed = parse_manifest(yaml.safe_dump(manifest_body), __version__)
    except ScafValidationError as error:
        raise ScafValidationError(f"Invalid .scaf/manifest.yml: {error}") from error
    names = {dependency.name for dependency in parsed.dependencies}
    _validate_classifications(manifest.get("classifications"), names)
    lock = _load_mapping(read, "lock.yml")
    _validate_source(lock.get("parent"), ".scaf/lock.yml parent", locked=True)
    children = lock.get("children")
    if not isinstance(children, dict) or children.keys() != names:
        raise ScafValidationError(
            "Children in .scaf/lock.yml must match .scaf/manifest.yml"
        )
    for name in sorted(names):
        _validate_source(children[name], f".scaf/lock.yml child {name!r}", locked=True)
    answers = {
        name: _load_mapping(read, f"answers/{name}.yml", versioned=False)
        for name in ("parent", *sorted(names))
    }
    return ProjectState(manifest, lock, answers, _load_files(read))


def load_locked_project_state(project_root: Path) -> ProjectState:
    """Read and validate live state after recovery, without exposing its contents."""
    project = require_project_lock(project_root)
    metadata = project.metadata
    location = metadata.path

    def read(name: str) -> str:
        nonlocal location
        location = metadata.path / name
        with metadata.parent(name) as (parent, basename):
            file = parent.snapshot(basename) if parent is not None else None
            if file is None:
                raise FileNotFoundError
            return file.content.decode("utf-8")

    try:
        state = deserialize_project_state(read)
    except Exception as error:
        # Parser and schema errors can quote data. Report only safe details.
        cause = error
        while cause.__cause__ is not None:
            cause = cause.__cause__
        position = ""
        detail = f" ({type(cause).__name__})"
        if isinstance(cause, json.JSONDecodeError):
            position = f":{cause.lineno}:{cause.colno}"
        elif location.suffix == ".yml" and isinstance(
            cause, (yaml.YAMLError, ValueError, OverflowError, RecursionError, KeyError)
        ):
            position = yaml_error_position(cause)
            detail = f": {yaml_error_detail(cause)}"
        raise ScafValidationError(
            f"{location}{position}: invalid project state{detail}"
        ) from None

    requested = state.manifest["parent"]["requested_ref"]
    if requested != state.lock["parent"]["requested_ref"] or any(
        spec.get("ref") != state.lock["children"][spec["name"]]["requested_ref"]
        for spec in state.manifest.get("dependencies", [])
    ):
        raise ScafValidationError(
            f"{metadata.path}: requested refs in lock.yml do not match manifest.yml"
        )
    return state
