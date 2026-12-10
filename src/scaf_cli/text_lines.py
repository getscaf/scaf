# All line boundaries recognized by str.splitlines().
_LINE_ENDINGS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def _line_key(line: str) -> str:
    return line.rstrip(_LINE_ENDINGS)


def dedupe_line_body(content: str, seen: set[str]) -> str:
    """Keep the first occurrence (and its original ending) of each line."""
    kept = []
    for line in content.splitlines(keepends=True):
        key = _line_key(line)
        if key not in seen:
            seen.add(key)
            kept.append(line)
    return "".join(kept)
