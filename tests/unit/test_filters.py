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


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_section_ignores_fenced_headings_before_and_inside_section(filters, fence):
    intro = f"{fence}markdown\n## Build\nnot the section\n{fence}\n"
    body = f"Run make.\n{fence}markdown\n## literal\n{fence}\nKeep this."
    content = f"{intro}## Build\n{body}\n## Install\nIgnore this."
    assert filters["section"](content, "## Build") == body


@pytest.mark.parametrize("list_marker", ["-", "2."])
def test_section_ignores_headings_in_list_fences(filters, list_marker):
    text = (
        f"{list_marker} ```markdown\n  ## Build\n## Build\nnot the section\n  ```\n"
        "## Build\nRun make.\n## Install\nIgnore this."
    )
    assert filters["section"](text, "## Build") == "Run make."


@pytest.mark.parametrize(
    ("opener", "body", "closer"),
    [
        ("- - ```markdown", "    ## Build\nnot the section", "    ```"),
        ("> ```", "## Build\nnot the section", ">```\t"),
        ("1. ~~~~", "~~~\n## Build\nnot the section", "1. ~~~~~"),
    ],
)
def test_section_ignores_fences_in_nested_containers(filters, opener, body, closer):
    text = f"{opener}\n{body}\n{closer}\n## Build\nRun make.\n## Install\nIgnore this."
    assert filters["section"](text, "## Build") == "Run make."


def test_section_only_recognizes_headings_at_column_zero(filters):
    text = "  ## X\nnot the section\n## X\nkeep this\n  ## Indented\nkeep this too\n## Stop"
    assert filters["section"](text, "## X") == "keep this\n  ## Indented\nkeep this too"
    assert filters["section"]("  ## X\nnot the section", "## X", required=False) == ""


def test_between_excludes_markers(filters):
    assert filters["between"](
        "pre<open> included </close>post", "<open>", "</close>"
    ) == (" included ")


@pytest.mark.parametrize(
    ("name", "text", "markers", "missing"),
    [
        ("section", "## Install\n", ("## Development",), "Heading"),
        ("between", "</close>", ("<open>", "</close>"), r"Marker \(start\)"),
        ("between", "</close><open>", ("<open>", "</close>"), r"Marker \(end\)"),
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
@pytest.mark.parametrize("pattern", ["[", "x{999999999999999999999}"])
def test_invalid_regex_is_a_template_error(filters, name, pattern):
    with pytest.raises(ScafTemplateError, match="regular expression"):
        filters[name]("", pattern)


def test_dedupe_keeps_first_line_and_its_original_ending(filters):
    assert filters["dedupe_lines"]("z\r\nx\nz\nx\r\n z\r\nlast") == "z\r\nx\n z\r\nlast"


def test_dedupe_treats_all_splitlines_boundaries_as_line_endings(filters):
    assert filters["dedupe_lines"]("a\fother\u2028a\nother\r\n") == "a\fother\u2028"
