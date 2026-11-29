from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from .create import CreateOptions, create_project
from .errors import ScafError
from .version import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scaf")
    parser.add_argument("--version", action="version", version=f"scaf {__version__}")
    commands = parser.add_subparsers(dest="command")

    create = commands.add_parser("create")
    create.add_argument("parent_repo")
    create.add_argument("destination")
    create.add_argument("--vcs-ref")
    create.add_argument("--answers-file", type=Path)
    create.add_argument("--defaults", action="store_true")

    preview = commands.add_parser("preview")
    preview.add_argument("parent_repo")

    validate = commands.add_parser("validate")
    validate.add_argument("parent_repo_or_path")

    commands.add_parser("update")
    commands.add_parser("status")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command is None:
            parser.print_help()
        elif args.command == "create":
            create_project(
                CreateOptions(
                    args.parent_repo,
                    Path(args.destination),
                    args.vcs_ref,
                    args.answers_file,
                    args.defaults,
                    {},
                ),
                Path.cwd(),
            )
    except ScafError as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 2
    return 0


def console_main() -> None:
    raise SystemExit(main())
