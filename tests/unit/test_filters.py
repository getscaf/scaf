import pytest
from jinja2 import Environment

from scaf_cli.errors import ScafTemplateError
from scaf_cli.filters import register_builtin_filters


@pytest.fixture
def filters():
    env = Environment(autoescape=True)
    register_builtin_filters(env)
    return env.filters


@pytest.mark.parametrize("boundary", ["## Install", "# Appendix"])
def test_section_includes_nested_headings_and_stops_at_boundary(filters, boundary):
    document = (
        "# Readme\n## Development\n\n  Run make.\n### Debug\nRun make debug.\n\n"
        f"{boundary}\nIgnored."
    )
    assert filters["section"](document, "## Development") == (
        "Run make.\n### Debug\nRun make debug."
    )


def test_between_excludes_markers(filters):
    assert filters["between"](
        "pre<open> included </close>post", "<open>", "</close>"
    ) == (" included ")


@pytest.mark.parametrize(
    ("name", "text", "markers", "missing"),
    [
        ("section", "## Install\n", ("## Development",), "## Development"),
        ("between", "</close>", ("<open>", "</close>"), "<open>"),
        ("between", "</close><open>", ("<open>", "</close>"), "</close>"),
    ],
)
def test_missing_markers_are_errors_unless_optional(
    filters, name, text, markers, missing
):
    with pytest.raises(ScafTemplateError, match=missing):
        filters[name](text, *markers)
    assert filters[name](text, *markers, required=False) == ""


def test_line_filters_preserve_order_and_endings(filters):
    text = "x1\r\nyes\nx2\rz\nx3"
    assert filters["lines_matching"](text, r"x\d$") == "x1\r\nx2\rx3"
    assert filters["lines_removing"](text, r"x\d$") == "yes\nz\n"


@pytest.mark.parametrize("name", ["lines_matching", "lines_removing"])
def test_invalid_regex_is_a_template_error(filters, name):
    with pytest.raises(ScafTemplateError, match="regular expression"):
        filters[name]("", "[")


def test_dedupe_keeps_first_line_and_its_original_ending(filters):
    assert filters["dedupe_lines"]("z\r\nx\nz\nx\r\n z\r\nlast") == "z\r\nx\n z\r\nlast"
