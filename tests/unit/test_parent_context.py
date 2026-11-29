from scaf_cli.copier_render import ChildRender
from scaf_cli.inventory import FileRecord
from scaf_cli.parent_context import build_parent_context


def test_parent_namespace_is_sorted_and_only_exposes_allowed_text(copier_template):
    child = ChildRender(
        name="python",
        source=copier_template({}),
        answers={"hidden": "do not expose"},
        files={
            "logo.png": FileRecord("logo.png", b"\xff", 0o644, "binary"),
            "README.md": FileRecord("README.md", b"# Python\n", 0o644, "text"),
            "Makefile": FileRecord("Makefile", b"build:\n", 0o644, "text"),
        },
        excluded=("excluded.txt",),
        suppressed=("README.md",),
        context_paths=("logo.png", "README.md", "Makefile"),
    )
    context = build_parent_context([child], ["Makefile", "README.md"])
    assert context == {
        "scaf": {
            "children": {
                "python": {
                    "paths": ["Makefile", "README.md", "logo.png"],
                    "text": {"Makefile": "build:\n", "README.md": "# Python\n"},
                }
            },
            "compose": {"required_paths": ["Makefile", "README.md"]},
        }
    }


def test_paths_include_unallowlisted_text_and_required_paths_keep_input_order(
    copier_template,
):
    child = ChildRender(
        name="python",
        source=copier_template({}),
        answers={},
        files={"private.txt": FileRecord("private.txt", b"private", 0o644, "text")},
        excluded=(),
        suppressed=(),
        context_paths=(),
    )
    assert build_parent_context([child], ["z", "a"]) == {
        "scaf": {
            "children": {"python": {"paths": ["private.txt"], "text": {}}},
            "compose": {"required_paths": ["z", "a"]},
        }
    }
