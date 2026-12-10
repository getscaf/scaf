from semantic_version import Version

from .errors import ScafValidationError


def require_minimum_version(required: str | None, current: str) -> None:
    if required is None:
        return
    try:
        if not required.isascii() or any(char.isspace() for char in required):
            raise ValueError("SemVer must be ASCII and cannot contain whitespace")
        minimum = Version(required)
        running = Version(current)
    except ValueError as error:
        raise ScafValidationError(
            f"_min_scaf_version must be a SemVer 2.0.0 string: {required!r}"
        ) from error
    if running < minimum:
        raise ScafValidationError(
            f"This template requires Scaf {minimum} or newer; running {running}."
        )
