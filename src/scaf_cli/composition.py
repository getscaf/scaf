from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from .inventory import FileRecord
from .manifest import ComposeManifest, ConcatRule
from .ownership import Owner, _require_no_issues, _strategy_records

if TYPE_CHECKING:
    from .copier_render import ChildRender


# All line boundaries recognized by str.splitlines().
_LINE_ENDINGS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def _concat(path: str, rule: ConcatRule, records: list[FileRecord]) -> FileRecord:
    bodies = [record.text for record in records]
    if rule.dedupe_lines:
        seen = set()
        for index, body in enumerate(bodies):
            kept = []
            for line in body.splitlines(keepends=True):
                key = line.rstrip(_LINE_ENDINGS)
                if key not in seen:
                    seen.add(key)
                    kept.append(line)
            bodies[index] = "".join(kept)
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
            records, issues = _strategy_records(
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
    _require_no_issues(conflicts)
    return composed
