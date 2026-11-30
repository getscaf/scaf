import errno
import hashlib
import os
import re
import stat
import subprocess  # nosec B404
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import ScafError, ScafValidationError

# Omitted commands still belong to argparse, not the legacy template chooser.
RESERVED_COMMANDS = frozenset(
    {"create", "preview", "validate", "update", "status", "eject"}
)
FULLSTACK = "https://github.com/sixfeetup/scaf-fullstack-template.git"
LAMBDA = "https://github.com/sixfeetup/scaf-aws-lambda-app-template.git"

# Pre-uv tags v20220826a through v1.26.2 (v20220826a lacks the file).
# for tag in $(git tag --merged v1.26.2); do git cat-file -e "$tag:scaf" 2>/dev/null &&
#   git show "$tag:scaf" | sha256sum; done | cut -d ' ' -f1 | sort -u
_LEGACY_LAUNCHER_HASHES = frozenset(
    {
        "03d404d83ffac46b2e14ef27caefa9c7714f10c3b4d204b22ba3d73d5c4b88ea",
        "1f18924cd7b5e9f4f5351aa4bbd9538c69ac66e0c488a498daf4091802a73165",
        "209f0ce6d6e7105f671dcae6bc94a89e78b440849d43b7e803de46c1e657890e",
        "36ca726d382eeac68acdf9ee685da25f9b2715f89e962f7128968d0c7d282d19",
        "425893477059f6fd4a34a76c380766acc3980296dff75b8aed85ae88cd677f2b",
        "444765676adb8fd86bd3f351378bce7a07ef7e620212d4ad34d3be12177379cd",
        "4d55fe10ba23a33cba222f877f69c2a3caad9e093133f3966c36af2b35225e29",
        "540e3cf75e3d401deaea2eb8a27d13834c72aab71f06c0307d3aea57612320f3",
        "7947b5d22f32621631143c5bee9d8e32a03fc341d1d7c6117572d0f41c4d3f75",
        "8e6ffd770a7e1a58d6e7a16fff41ea6dfe4dfe84cecb982c3b917f0663531acb",
        "a522fd64de29b1f0e0a73d7797016742c73321daae25db9f442911d670886aa1",
        "d2a84fbc7916550d0b12c2161300731b441d985af87bf791fe3ee6de587e2a61",
        "d33519fd7fad48b82736c156148695309a358a78fa5d86010db86f6e31bf4551",
    }
)
_MAX_LEGACY_LAUNCHER_SIZE = 94_189  # Largest `git cat-file -s "$tag:scaf"` (v1.22.0).


@dataclass(frozen=True)
class LegacyInvocation:
    argv: list[str]
    injected_answers: Mapping[str, object]


def _choose_template() -> str:
    print("Please choose a template:")
    print("1) SFU Full Stack Template")
    print("2) AWS Lambda App Template")
    try:
        choice = input(
            "Enter the number corresponding to your choice (1 or 2): "
        ).strip()
    except (EOFError, KeyboardInterrupt):
        raise ScafValidationError("Template selection stopped by user.") from None
    if choice == "2":
        return LAMBDA
    if choice != "1":
        print("Invalid choice. Using default SFU Full Stack Template.")
    return FULLSTACK


def normalize_legacy_argv(argv: Sequence[str]) -> LegacyInvocation:
    if not argv or argv[0] in RESERVED_COMMANDS or argv[0].startswith("-"):
        return LegacyInvocation(list(argv), {})

    slug, *tail = argv
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
        raise ScafValidationError(
            "The project slug may contain only letters, numbers, underscores and hyphens."
        )

    options = []
    template = None
    remaining = iter(tail)
    for arg in remaining:
        if template is not None:
            raise ScafValidationError("The legacy template locator must come last.")
        option, separator, value = arg.partition("=")
        if arg in {"--help", "-h"}:
            return LegacyInvocation(["create", "--help"], {})
        if arg == "--defaults":
            options.append(arg)
        elif option in {"--vcs-ref", "--answers-file"}:
            if not separator:
                value = next(remaining, "")
            if not value or (not separator and value.startswith("-")):
                raise ScafValidationError(f"{option} requires a value.")
            options.append(f"{option}={value}" if separator else option)
            if not separator:
                options.append(value)
        elif arg.startswith("-"):
            raise ScafValidationError(f"Unrecognized legacy option: {arg!r}.")
        elif not arg:
            raise ScafValidationError("The legacy template locator is empty.")
        else:
            template = arg

    return LegacyInvocation(
        ["create", template or _choose_template(), slug, *options],
        {"is_project_slug": slug.replace("-", "_")},
    )


def _remove_legacy_launcher(launcher: Path) -> bool:
    try:
        # The bin directory itself may be a symlink. Anchor all entry operations
        # to the directory we opened, without following a symlink at `scaf`.
        bin_fd = os.open(launcher.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            if _unlink_recognized_script(bin_fd, launcher.name):
                return True
        finally:
            os.close(bin_fd)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise ScafError(
            f"Cannot remove legacy launcher '{launcher}': {error}"
        ) from error
    print(f"Leaving '{launcher}' in place: not a verified pre-uv Scaf launcher.")
    return False


def _unlink_recognized_script(bin_fd: int, name: str) -> bool:
    entry = os.lstat(name, dir_fd=bin_fd)
    if not stat.S_ISREG(entry.st_mode):
        return False
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=bin_fd)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.EACCES, errno.EPERM):
            return False
        raise
    try:
        if not os.path.samestat(entry, os.fstat(fd)):
            return False
        contents = os.read(fd, _MAX_LEGACY_LAUNCHER_SIZE + 1)
        if len(contents) != entry.st_size or len(contents) > _MAX_LEGACY_LAUNCHER_SIZE:
            return False
        if hashlib.sha256(contents).hexdigest() not in _LEGACY_LAUNCHER_HASHES:
            return False
        current = os.lstat(name, dir_fd=bin_fd)
        if not os.path.samestat(entry, current) or current.st_size != len(contents):
            return False
        os.unlink(name, dir_fd=bin_fd)
        return True
    finally:
        os.close(fd)


def run_maintenance(*, upgrade: bool) -> None:
    env = os.environ.copy()
    preferred = env.get("PREFERRED_BIN_FOLDER")
    if upgrade:
        args = ["install", "--force", "git+https://github.com/sixfeetup/scaf.git@main"]
        if preferred:
            env["UV_TOOL_BIN_DIR"] = preferred
        try:
            subprocess.run(
                ["uv", "tool", *args], check=True, env=env
            )  # nosec B603, B607
        except (OSError, subprocess.CalledProcessError) as error:
            raise ScafError(f"uv tool install failed: {error}") from error
        return

    bin_dir = Path(preferred) if preferred else Path.home() / ".local" / "bin"
    _uninstall(bin_dir / "scaf", env)


def _uninstall(launcher: Path, env: dict[str, str]) -> None:
    operation = "list"
    failure = None
    stderr = ""
    env["NO_COLOR"] = "1"
    try:
        listed = subprocess.run(  # nosec B603, B607
            ["uv", "tool", "list"],
            check=True,
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
        )
        # Match only the package heading (`scaf v...`), not other tools'
        # executable entries (`- scaf`) or similarly named packages.
        if any(line.startswith("scaf ") for line in listed.stdout.splitlines()):
            operation = "uninstall"
            result = subprocess.run(  # nosec B603, B607
                ["uv", "tool", "uninstall", "scaf"],
                check=True,
                env=env,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            stderr = result.stderr
    except subprocess.CalledProcessError as error:
        failure = error
        stderr = error.stderr or ""
    except OSError as error:
        failure = error

    if stderr:
        print(stderr, end="", file=sys.stderr)
    removed = _remove_legacy_launcher(launcher)
    if failure is not None:
        raise ScafError(f"uv tool {operation} failed: {failure}") from failure
    if operation == "list" and not removed:
        raise ScafError(
            "Scaf is not installed as a uv tool or a verified legacy launcher."
        )
