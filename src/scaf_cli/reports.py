from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from .ownership import OwnershipAnalysis


@dataclass(frozen=True)
class ValidationReport:
    parent: str
    children: tuple[str, ...]
    deferred_checks: tuple[str, ...]


def format_validation(report: ValidationReport) -> str:
    lines = [f"Scaf Validation — {report.parent}", "", "Children:"]
    lines.extend(f"  {name}" for name in report.children or ("(none)",))
    if report.deferred_checks:
        lines.extend(("", "Deferred checks:"))
        lines.extend(f"  {check}" for check in sorted(report.deferred_checks))
    return "\n".join(lines)


@dataclass(frozen=True)
class SourceSummary:
    locator: str
    requested_ref: str | None
    selected_ref: str
    commit: str


@dataclass(frozen=True)
class ComposeRuleSummary:
    path: str
    strategy: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class PreviewReport:
    parent: SourceSummary
    children: tuple[SourceSummary, ...]
    # Child entries are keyed by name in the same manifest order as children.
    classifications: Mapping[str, Mapping[str, tuple[str, ...]]]
    ownership: OwnershipAnalysis
    compose_rules: tuple[ComposeRuleSummary, ...]


def _format_source(source: SourceSummary) -> str:
    request = (
        "default"
        if source.requested_ref is None
        else f"requested {source.requested_ref}"
    )
    return f"{source.locator} — ref {source.selected_ref} ({request}), commit {source.commit}"


def format_preview(report: PreviewReport) -> str:
    lines = [f"Scaf Preview — {_format_source(report.parent)}", "", "Children:"]
    lines.extend(
        f"  {name}: {_format_source(child)}"
        for name, child in zip(report.classifications, report.children, strict=True)
    )
    if not report.children:
        lines.append("  (none)")

    lines.extend(("", "Required compose paths:"))
    for rule in sorted(report.compose_rules, key=lambda rule: rule.path):
        lines.append(f"  {rule.path} → {rule.strategy}: {', '.join(rule.sources)}")
    if not report.compose_rules:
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
    counts = Counter(owner.kind for owner in report.ownership.by_path.values())
    lines.extend(f"  {kind}: {count}" for kind, count in sorted(counts.items()))
    if not counts:
        lines.append("  (none)")
    if not report.ownership.conflicts:
        lines.extend(("", "All final paths have exactly one owner."))
    return "\n".join(lines)
