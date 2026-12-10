import pytest

from scaf_cli.errors import ScafValidationError
from scaf_cli.paths import RootGlob, normalize_relative_path


@pytest.mark.parametrize(
    "raw", ["", "/README.md", "../README.md", "a/../b", r"docs\\x.md", "a\x00b"]
)
def test_rejects_unsafe_relative_paths(raw):
    with pytest.raises(ScafValidationError):
        normalize_relative_path(raw, "compose path")


def test_rejects_nul_in_glob_pattern():
    with pytest.raises(ScafValidationError, match="Invalid context"):
        RootGlob.parse("docs/*\x00.md", "context")


def test_normalizes_dot_segments_without_changing_case():
    assert (
        normalize_relative_path("./Docs/./Guide.md", "compose path") == "Docs/Guide.md"
    )


def test_globs_are_root_anchored():
    root_readme = RootGlob.parse("README.md", "context")
    all_readmes = RootGlob.parse("**/README.md", "context")
    direct_docs = RootGlob.parse("docs/*.md", "context")
    assert root_readme.matches("README.md")
    assert not root_readme.matches("nested/README.md")
    assert all_readmes.matches("README.md")
    assert all_readmes.matches("nested/README.md")
    assert direct_docs.matches("docs/guide.md")
    assert not direct_docs.matches("docs/deep/guide.md")


def test_double_star_matches_deep_paths():
    glob = RootGlob.parse("**/README.md", "context")
    prefix = "d/" * 1_200
    assert glob.matches(prefix + "README.md")
    assert not glob.matches(prefix + "OTHER.md")


def test_bracket_escapes_match_literal_brackets():
    escaped = RootGlob.parse("pages/[[][[]...slug[]][]].tsx", "exclude")
    assert escaped.matches("pages/[[...slug]].tsx")
    assert not RootGlob.parse("pages/[[...slug]].tsx", "exclude").matches(
        "pages/[[...slug]].tsx"
    )


def test_segment_operators_are_case_sensitive():
    assert RootGlob.parse("src/?.py", "context").matches("src/a.py")
    assert not RootGlob.parse("src/?.py", "context").matches("src/ab.py")
    assert RootGlob.parse("src/[ab].py", "context").matches("src/a.py")
    assert RootGlob.parse("src/[!a].py", "context").matches("src/b.py")
    assert not RootGlob.parse("README.md", "context").matches("readme.md")


def test_double_star_only_crosses_directories_as_a_complete_segment():
    glob = RootGlob.parse("docs/**.md", "context")
    assert glob.matches("docs/guide.md")
    assert not glob.matches("docs/deep/guide.md")
