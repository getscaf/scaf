import re

from jinja2 import Environment

from .errors import ScafTemplateError

_ATX_HEADING = re.compile(r"^(#{1,6})(?:[ \t]+|$)")
_FENCE = re.compile(
    r"^[ \t]*(?P<list_marker>(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)?"
    r"(?P<marker>`{3,}|~{3,})(?P<tail>.*)$"
)


def section(content: str, heading: str, required: bool = True) -> str:
    """Extract a column-zero ATX section, ignoring backtick and tilde fences.

    Fences can open at any indentation, including after a list marker.
    """
    lines = content.splitlines(keepends=True)
    fence = ""
    start = None
    level = 0
    for index, line in enumerate(lines):
        line = line.rstrip("\r\n")
        marker = _FENCE.match(line)
        if fence:
            if (
                marker
                and not marker["list_marker"]
                and marker["marker"].startswith(fence)
                and not marker["tail"].strip(" \t")
            ):
                fence = ""
            continue
        if marker and (marker["marker"].startswith("~") or "`" not in marker["tail"]):
            fence = marker["marker"]
            continue
        match = _ATX_HEADING.match(line)
        if not match:
            continue
        if start is not None and len(match[1]) <= level:
            return "".join(lines[start:index]).strip()
        if start is None and line.strip() == heading.strip():
            start = index + 1
            level = len(match[1])
    if start is not None:
        return "".join(lines[start:]).strip()
    if required:
        raise ScafTemplateError(
            f"Heading {heading!r} was not found; use required=False if optional."
        )
    return ""


def between(
    content: str, start_marker: str, end_marker: str, required: bool = True
) -> str:
    start = content.find(start_marker)
    if start >= 0:
        start += len(start_marker)
        end = content.find(end_marker, start)
        if end >= 0:
            return content[start:end]
    if required:
        missing = start_marker if start < 0 else end_marker
        raise ScafTemplateError(
            f"Marker {missing!r} was not found; use required=False if optional."
        )
    return ""


def _matching_lines(content: str, pattern: str, keep_matches: bool) -> str:
    try:
        regex = re.compile(pattern)
    except (re.error, OverflowError) as error:
        raise ScafTemplateError(
            f"Invalid regular expression {pattern!r}: {error}"
        ) from error
    return "".join(
        line
        for line in content.splitlines(keepends=True)
        if bool(regex.search(line.rstrip("\r\n"))) == keep_matches
    )


def lines_matching(content: str, pattern: str) -> str:
    return _matching_lines(content, pattern, True)


def lines_removing(content: str, pattern: str) -> str:
    return _matching_lines(content, pattern, False)


def dedupe_lines(content: str) -> str:
    seen: set[str] = set()
    result = []
    for line in content.splitlines(keepends=True):
        key = line.rstrip("\r\n")
        if key not in seen:
            seen.add(key)
            result.append(line)
    return "".join(result)


def register_builtin_filters(environment: Environment) -> None:
    environment.filters.update(
        section=section,
        between=between,
        lines_matching=lines_matching,
        lines_removing=lines_removing,
        dedupe_lines=dedupe_lines,
    )
