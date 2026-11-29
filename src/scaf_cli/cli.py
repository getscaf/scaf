from __future__ import annotations

import argparse
from collections.abc import Sequence

from .version import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scaf")
    parser.add_argument("--version", action="version", version=f"scaf {__version__}")
    commands = parser.add_subparsers(dest="command")

    create = commands.add_parser("create")
    create.add_argument("parent_repo")
    create.add_argument("destination")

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
    if args.command is None:
        parser.print_help()
    return 0


def console_main() -> None:
    raise SystemExit(main())
