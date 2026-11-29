import errno
import os
import re
import stat
import subprocess  # nosec B404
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


def _remove_legacy_launcher(launcher: Path) -> None:
    try:
        # The bin directory itself may be a symlink. Anchor all entry operations
        # to the directory we opened, without following a symlink at `scaf`.
        bin_fd = os.open(launcher.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            if _unlink_recognized_script(bin_fd, launcher.name):
                return
        finally:
            os.close(bin_fd)
    except FileNotFoundError:
        return
    except OSError as error:
        raise ScafError(
            f"Cannot remove legacy launcher '{launcher}': {error}"
        ) from error
    print(f"Leaving '{launcher}' in place: not a verified pre-uv Scaf launcher.")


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
        prefix = os.read(fd, 4096)
        # Shebang and help heading from the historical single-file launcher.
        if not prefix.startswith(b"#!/usr/bin/env bash\n") or (
            b"\nScaf - Project scaffolding CLI tool\n" not in prefix
        ):
            return False
        if not os.path.samestat(entry, os.lstat(name, dir_fd=bin_fd)):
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
    else:
        args = ["uninstall", "scaf"]
    try:
        subprocess.run(["uv", "tool", *args], check=True, env=env)  # nosec B603, B607
    except (OSError, subprocess.CalledProcessError) as error:
        raise ScafError(f"uv tool {args[0]} failed: {error}") from error
    finally:
        if not upgrade:
            bin_dir = Path(preferred) if preferred else Path.home() / ".local" / "bin"
            _remove_legacy_launcher(bin_dir / "scaf")
