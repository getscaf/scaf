from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from .create import CreateOptions, create_project
from .errors import CleanupNote, ScafError, ScafValidationError
from .legacy import normalize_legacy_argv, run_maintenance
from .preview import PreviewOptions, preview_parent
from .reports import format_preview, format_status, format_validation
from .status import status_project
from .update import update_project
from .validate import validate_parent
from .version import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scaf")
    parser.add_argument("--version", action="version", version=f"scaf {__version__}")
    maintenance = parser.add_mutually_exclusive_group()
    maintenance.add_argument(
        "--upgrade", action="store_true", help="Upgrade Scaf with uv"
    )
    maintenance.add_argument(
        "--uninstall", action="store_true", help="Uninstall Scaf with uv"
    )
    commands = parser.add_subparsers(dest="command")

    create = commands.add_parser("create")
    create.add_argument("parent_repo")
    create.add_argument("destination")
    create.add_argument("--vcs-ref")
    create.add_argument("--answers-file", type=Path)
    create.add_argument("--defaults", action="store_true")

    preview = commands.add_parser(
        "preview",
        description="Render for an ownership report. Only use with trusted parent and child templates.",
    )
    preview.add_argument("parent_repo")
    preview.add_argument("--vcs-ref")
    preview.add_argument("--answers-file", type=Path)
    preview.add_argument("--defaults", action="store_true")

    validate = commands.add_parser(
        "validate",
        description="Check a local parent as it is on disk, or a Git URL at its default ref.",
    )
    validate.add_argument("parent_repo_or_path")
    validate.add_argument(
        "--offline",
        action="store_true",
        help="Check only a local parent; skip children",
    )

    update = commands.add_parser(
        "update",
        description="Update the current Compose project. Only use with trusted parent and child templates.",
    )
    update.add_argument("--vcs-ref")
    commands.add_parser("status")
    return parser


def _print_error(message: str, error: BaseException) -> None:
    print(message, file=sys.stderr)
    for note in getattr(error, "__notes__", ()):
        if isinstance(note, CleanupNote):
            print(note, file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        parser = build_parser()
        invocation = normalize_legacy_argv(sys.argv[1:] if argv is None else argv)
        args = parser.parse_args(invocation.argv)
        if args.upgrade or args.uninstall:
            if args.command is not None:
                raise ScafValidationError(
                    "Use --upgrade or --uninstall without a command."
                )
            run_maintenance(upgrade=args.upgrade)
        elif args.command is None:
            parser.print_help()
        elif args.command == "create":
            create_project(
                CreateOptions(
                    args.parent_repo,
                    Path(args.destination),
                    args.vcs_ref,
                    args.answers_file,
                    args.defaults,
                    invocation.injected_answers,
                ),
                Path.cwd(),
            )
        elif args.command == "preview":
            report = preview_parent(
                PreviewOptions(
                    args.parent_repo, args.vcs_ref, args.answers_file, args.defaults
                ),
                Path.cwd(),
            )
            print(format_preview(report))
        elif args.command == "validate":
            report = validate_parent(args.parent_repo_or_path, args.offline, Path.cwd())
            print(format_validation(report))
        elif args.command == "update":
            update_project(Path.cwd(), args.vcs_ref)
        elif args.command == "status":
            print(format_status(status_project(Path.cwd())))
    except KeyboardInterrupt as error:
        _print_error("scaf: interrupted", error)
        return 130
    except ScafError as error:
        _print_error(f"{type(error).__name__}: {error}", error)
        return 2
    return 0


def console_main() -> None:
    raise SystemExit(main())
