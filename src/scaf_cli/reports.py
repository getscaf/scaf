from dataclasses import dataclass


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
