import re

from jinja2 import Environment

from .errors import ScafTemplateError

_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+|$)")


def section(content: str, heading: str, required: bool = True) -> str:
    lines = content.splitlines(keepends=True)
    for start, line in enumerate(lines):
        match = _ATX_HEADING.match(line.rstrip("\r\n"))
        if match and line.strip() == heading.strip():
            level = len(match[1])
            for end in range(start + 1, len(lines)):
                other = _ATX_HEADING.match(lines[end].rstrip("\r\n"))
                if other and len(other[1]) <= level:
                    return "".join(lines[start + 1 : end]).strip()
            return "".join(lines[start + 1 :]).strip()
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
    except re.error as error:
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
