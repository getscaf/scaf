import pytest
from semantic_version import Version

from scaf_cli.cli import build_parser, main
from scaf_cli.version import __version__


def test_parser_exposes_v1_commands():
    parser = build_parser()
    args = parser.parse_args(["create", "parent", "destination"])
    assert args.command == "create"
    assert args.parent_repo == "parent"
    assert args.destination == "destination"


def test_version_is_semver():
    assert str(Version(__version__)) == __version__


def test_main_exits_zero_for_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"scaf {__version__}"
