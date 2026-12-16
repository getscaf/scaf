from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .ownership import OwnershipAnalysis


@dataclass(frozen=True)
class SourceSummary:
    locator: str
    requested_ref: str | None
    selected_ref: str
    commit: str


def _format_source(source: SourceSummary) -> str:
    request = (
        "default"
        if source.requested_ref is None
        else f"requested {source.requested_ref}"
    )
    return f"{source.locator} — ref {source.selected_ref} ({request}), commit {source.commit}"


@dataclass(frozen=True)
class WorkingCopySummary:
    path: Path
    in_git: bool
    head: str | None = None
    dirty: bool | None = None


def _format_working_copy(source: WorkingCopySummary) -> str:
    path = f"{source.path} — working copy"
    if not source.in_git:
        return f"{path}, not a Git repository"
    revision = f"at {source.head}" if source.head else "with no HEAD commit"
    if source.dirty is None:
        return f"{path} {revision}, Git status unavailable"
    changes = "uncommitted changes" if source.dirty else "no uncommitted changes"
    connector = "with" if source.head else "and"
    return f"{path} {revision} {connector} {changes}"


@dataclass(frozen=True)
class ValidationReport:
    parent: WorkingCopySummary | SourceSummary
    children: tuple[str, ...]
    deferred_checks: tuple[str, ...]


def format_validation(report: ValidationReport) -> str:
    parent = report.parent
    label = (
        _format_source(parent)
        if isinstance(parent, SourceSummary)
        else _format_working_copy(parent)
    )
    lines = [f"Scaf Validation — {label}", "", "Children:"]
    lines.extend(f"  {name}" for name in report.children or ("(none)",))
    if report.deferred_checks:
        lines.extend(("", "Deferred checks:"))
        lines.extend(f"  {check}" for check in sorted(report.deferred_checks))
    return "\n".join(lines)


@dataclass(frozen=True)
class PreviewReport:
    parent: SourceSummary
    children: tuple[SourceSummary, ...]
    # Child entries are keyed by name in the same manifest order as children.
    classifications: Mapping[str, Mapping[str, tuple[str, ...]]]
    ownership: OwnershipAnalysis


def format_preview(report: PreviewReport) -> str:
    lines = [f"Scaf Preview — {_format_source(report.parent)}", "", "Children:"]
    lines.extend(
        f"  {name}: {_format_source(child)}"
        for name, child in zip(report.classifications, report.children, strict=True)
    )
    if not report.children:
        lines.append("  (none)")

    lines.extend(("", "Required compose paths:"))
    for path, owner in sorted(report.ownership.declared_rules.items()):
        lines.append(f"  {path} → {owner.kind}: {', '.join(owner.sources)}")
    if not report.ownership.declared_rules:
        lines.append("  (none)")

    for key, title in (
        ("excluded", "Excluded files"),
        ("suppressed", "Suppressed files"),
        ("context", "Context files"),
        ("pass_through", "Pass-through files"),
    ):
        lines.extend(("", f"{title}:"))
        for name, paths in report.classifications.items():
            lines.append(f"  {name}: {', '.join(sorted(paths[key])) or '(none)'}")
        if not report.children:
            lines.append("  (none)")

    if report.ownership.conflicts:
        lines.extend(("", "Unresolved conflicts:"))
        for issue in sorted(report.ownership.conflicts, key=lambda issue: issue.path):
            candidates = ", ".join(issue.candidates) or "none"
            lines.append(
                f"  {issue.path} [{issue.category}] ({candidates}): {issue.reason}"
            )

    lines.extend(("", "Managed file ownership (assigned paths):"))
    counts = Counter(output.owner.kind for output in report.ownership.by_path.values())
    lines.extend(f"  {kind}: {count}" for kind, count in sorted(counts.items()))
    if not counts:
        lines.append("  (none)")
    if not report.ownership.conflicts:
        lines.extend(("", "All final paths have exactly one owner."))
    return "\n".join(lines)


@dataclass(frozen=True)
class StatusReport:
    parent: Mapping[str, str]
    children: tuple[Mapping[str, str], ...]
    owner_counts: Mapping[str, int]
    excluded_count: int
    suppressed_count: int
    local_changes: tuple[str, ...]


def format_status(report: StatusReport) -> str:
    def escape(value: str) -> str:
        return value if value.isprintable() else repr(value)

    def format_lock(lock: Mapping[str, str]) -> str:
        repo = escape(lock["repo"])
        ref = escape(lock["selected_ref"])
        return f"{repo} — ref {ref}, commit {lock['commit']}"

    lines = ["Scaf Status", f"Parent: {format_lock(report.parent)}", "", "Children:"]
    lines.extend(
        f"  {child['name']}: {format_lock(child)}" for child in report.children
    )
    if not report.children:
        lines.append("  (none)")

    lines.extend(("", "Managed files by owner:"))
    lines.extend(
        f"  {kind}: {count}" for kind, count in sorted(report.owner_counts.items())
    )
    if not report.owner_counts:
        lines.append("  (none)")

    lines.extend(
        (
            "",
            f"Excluded files: {report.excluded_count}",
            f"Suppressed files: {report.suppressed_count}",
            "",
            "Local changes (potential update conflicts):",
        )
    )
    lines.extend(f"  {change}" for change in report.local_changes or ("(none)",))
    return "\n".join(lines)
