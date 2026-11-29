from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from json import dumps
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from .errors import ScafConflictError, ScafValidationError
from .inventory import FileRecord
from .manifest import ComposeManifest, ComposeRule, ConcatRule, PreferRule
from .paths import case_alias_groups, reserved_project_namespace

if TYPE_CHECKING:
    from .copier_render import ChildRender


@dataclass(frozen=True)
class Owner:
    kind: Literal["parent", "child", "render", "concat", "prefer"]
    sources: tuple[str, ...]


@dataclass(frozen=True)
class OwnershipConflict:
    path: str
    candidates: tuple[str, ...]
    reason: str
    category: Literal["conflict", "validation"] = "conflict"


@dataclass(frozen=True)
class OwnershipAnalysis:
    by_path: Mapping[str, Owner]
    conflicts: tuple[OwnershipConflict, ...]


def _rule_owner(rule: ComposeRule) -> Owner:
    if isinstance(rule, ConcatRule):
        return Owner("concat", rule.sources)
    if isinstance(rule, PreferRule):
        return Owner("prefer", (rule.source,))
    return Owner("render", ("parent",))


def _strategy_records(
    path: str,
    owner: Owner,
    children: Mapping[str, "ChildRender"],
    parent_files: Mapping[str, FileRecord],
) -> tuple[list[FileRecord], list[OwnershipConflict]]:
    if owner.kind == "render":
        if path in parent_files:
            return [parent_files[path]], []
        return [], [
            OwnershipConflict(
                path,
                ("parent",),
                f"render rule for {path!r} is missing its required parent output. "
                "Render this path in the parent template or change the compose rule.",
                "validation",
            )
        ]

    records = []
    conflicts = []
    for name in owner.sources:
        child = children.get(name)
        record = child.files.get(path) if child is not None else None
        if child is None:
            reason = "is an unknown child; select a declared child."
        elif record is None:
            reason = (
                "has excluded this output; adjust its exclude globs or select another child."
                if path in child.excluded
                else "is missing this output; render it in that child or select another child."
            )
        elif owner.kind == "concat" and record.kind == "binary":
            reason = "produces binary output; use UTF-8 text or a different strategy."
        else:
            records.append(record)
            continue
        conflicts.append(
            OwnershipConflict(
                path,
                (name,),
                f"{owner.kind} rule for {path!r}: source {name!r} {reason}",
                "validation",
            )
        )
    return records, conflicts


def _missing_rule(path: str, candidates: tuple[str, ...], parent: bool) -> str:
    children = ", ".join(
        repr(name) for name in (candidates[1:] if parent else candidates)
    )
    example = f"\n    compose:\n      {dumps(path, ensure_ascii=False)}:\n        strategy: render"
    if parent:
        return (
            f"Parent and child output from {children} overlap. "
            "Parent-over-child overwrite is not implicit. Declare ownership explicitly:"
            + example
        )
    return (
        f"Children {children} produce this path without a compose rule. "
        "Add a compose rule (for example, render it in the parent):"
        + example
        + "\n  Or suppress/exclude competing child output."
    )


def _structural_conflicts(paths: Iterable[str]) -> list[OwnershipConflict]:
    folded_paths = defaultdict(list)
    for path in sorted(paths):
        folded_paths[path.casefold()].append(path)

    conflicts = []
    for spellings in case_alias_groups(paths):
        affected = tuple(sorted(path for group in spellings.values() for path in group))
        names = ", ".join(repr(name) for name in sorted(spellings))
        conflicts.append(
            OwnershipConflict(
                affected[0],
                affected,
                f"Final path components {names} collide ignoring case. Rename or exclude competing outputs.",
            )
        )
    for folded, affected in folded_paths.items():
        prefix = folded
        while "/" in prefix:
            prefix = prefix.rsplit("/", 1)[0]
            for ancestor in folded_paths.get(prefix, ()):
                for path in affected:
                    conflicts.append(
                        OwnershipConflict(
                            ancestor,
                            (ancestor, path),
                            f"Final file {ancestor!r} is also a directory prefix of {path!r}. "
                            "Rename or exclude one of the outputs.",
                        )
                    )
    return conflicts


def analyze_ownership(
    manifest: ComposeManifest,
    children: Sequence["ChildRender"],
    parent_files: Mapping[str, FileRecord],
) -> OwnershipAnalysis:
    """Classify normalized render inventories and collect every ownership issue."""
    produced = defaultdict(list)
    passthrough = defaultdict(list)
    children_by_name = {child.name: child for child in children}
    for child in children:
        suppressed = set(child.suppressed)
        for path in child.files:
            produced[path].append(child.name)
            if path not in suppressed:
                passthrough[path].append(child.name)

    intended_paths = parent_files.keys() | passthrough.keys() | manifest.compose.keys()
    owners = {}
    conflicts = []
    # Check the reserved namespace even for suppressed-only child output.
    for path in sorted(intended_paths | produced.keys()):
        parent = path in parent_files
        child_names = tuple(produced.get(path, ()))
        rule = manifest.compose.get(path)
        reserved = reserved_project_namespace(path)
        if reserved:
            candidates = (("parent",) if parent else ()) + child_names
            conflicts.append(
                OwnershipConflict(
                    path,
                    candidates,
                    f"Targets reserved {reserved} metadata. Rename or exclude this output.",
                )
            )
        if rule is not None:
            owner = _rule_owner(rule)
            _, issues = _strategy_records(path, owner, children_by_name, parent_files)
            conflicts.extend(issues)
            if not issues:
                owners[path] = owner
        elif parent and child_names:
            candidates = ("parent",) + child_names
            conflicts.append(
                OwnershipConflict(
                    path, candidates, _missing_rule(path, candidates, parent)
                )
            )
        elif parent:
            owners[path] = Owner("parent", ("parent",))
        elif active := tuple(passthrough.get(path, ())):
            if len(active) == 1:
                owners[path] = Owner("child", active)
            else:
                conflicts.append(
                    OwnershipConflict(path, active, _missing_rule(path, active, parent))
                )

        if reserved:
            owners.pop(path, None)

    conflicts.extend(_structural_conflicts(intended_paths))
    return OwnershipAnalysis(
        MappingProxyType(owners),
        tuple(sorted(conflicts, key=lambda conflict: conflict.path)),
    )


def _require_no_issues(issues: Sequence[OwnershipConflict]) -> None:
    if issues:
        details = "\n".join(f"- {issue.path!r}: {issue.reason}" for issue in issues)
        error = (
            ScafConflictError
            if any(issue.category == "conflict" for issue in issues)
            else ScafValidationError
        )
        raise error(f"Cannot compose project:\n{details}")


def require_ownership_map(analysis: OwnershipAnalysis) -> Mapping[str, Owner]:
    _require_no_issues(analysis.conflicts)
    return analysis.by_path
