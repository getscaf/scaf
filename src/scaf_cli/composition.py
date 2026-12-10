from collections.abc import Mapping

from .inventory import FileRecord
from .ownership import ConcatOutput, ResolvedOutput
from .text_lines import dedupe_line_body


def _concat(path: str, output: ConcatOutput) -> FileRecord:
    rule = output.rule
    bodies = [record.text for record in output.records]
    if rule.dedupe_lines:
        seen: set[str] = set()
        bodies = [dedupe_line_body(body, seen) for body in bodies]
    text = (rule.header or "") + rule.separator.join(bodies)
    return FileRecord(path, text.encode("utf-8"), 0o644, "text")


def compose_files(
    ownership: Mapping[str, ResolvedOutput],
) -> Mapping[str, FileRecord]:
    """Build final files directly from the validated source selections."""
    return {
        path: (
            _concat(path, output) if isinstance(output, ConcatOutput) else output.record
        )
        for path, output in ownership.items()
    }
