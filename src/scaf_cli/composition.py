from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from .inventory import FileRecord
from .manifest import ComposeManifest, ConcatRule
from .ownership import Owner, require_no_issues, strategy_records
from .text_lines import dedupe_line_body

if TYPE_CHECKING:
    from .copier_render import ChildRender


def _concat(path: str, rule: ConcatRule, records: list[FileRecord]) -> FileRecord:
    bodies = [record.text for record in records]
    if rule.dedupe_lines:
        seen: set[str] = set()
        bodies = [dedupe_line_body(body, seen) for body in bodies]
    text = (rule.header or "") + rule.separator.join(bodies)
    return FileRecord(path, text.encode("utf-8"), 0o644, "text")


def compose_files(
    ownership: Mapping[str, Owner],
    manifest: ComposeManifest,
    children: Sequence["ChildRender"],
    parent_files: Mapping[str, FileRecord],
) -> Mapping[str, FileRecord]:
    """Build final file records from the resolved ownership map and inventories."""
    children_by_name = {child.name: child for child in children}
    composed = {}
    conflicts = []
    for path, owner in sorted(ownership.items()):
        if owner.kind == "parent":
            composed[path] = parent_files[path]
        elif owner.kind == "child":
            composed[path] = children_by_name[owner.sources[0]].files[path]
        else:
            records, issues = strategy_records(
                path, owner, children_by_name, parent_files
            )
            if issues:
                conflicts.extend(issues)
                continue
            if owner.kind == "concat":
                rule = manifest.compose[path]
                assert isinstance(rule, ConcatRule)
                composed[path] = _concat(path, rule, records)
            else:
                composed[path] = records[0]
    require_no_issues(conflicts)
    return composed
