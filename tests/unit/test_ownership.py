from pathlib import Path

import pytest

from scaf_cli.copier_render import ChildRender
from scaf_cli.errors import ScafConflictError, ScafValidationError
from scaf_cli.inventory import FileRecord
from scaf_cli.manifest import ComposeManifest, ConcatRule, PreferRule, RenderRule
from scaf_cli.ownership import (
    ConcatOutput,
    CopyOutput,
    Owner,
    analyze_ownership,
    require_ownership_map,
)
from scaf_cli.sources import ResolvedSource

PATH = "Makefile"
EMPTY = ComposeManifest(None, (), {})


def _files(*paths):
    return {path: FileRecord(path, b"test\n", 0o644, "text") for path in paths}


def _child(name, *paths, excluded=(), suppressed=()):
    return ChildRender(
        name,
        ResolvedSource("local", "local", Path("/child"), None, "branch", "main", "abc"),
        {},
        _files(*paths),
        excluded,
        suppressed,
        (),
    )


@pytest.mark.parametrize(
    "statuses, parent, expected, candidates",
    [
        ((), True, Owner("parent", ("parent",)), ()),
        (("active",), False, Owner("child", ("python",)), ()),
        (("active",), True, None, ("parent", "python")),
        (("suppressed",), False, None, ()),
        (("suppressed",), True, None, ("parent", "python")),
        (("active", "active"), False, None, ("python", "docker")),
        (("active", "active"), True, None, ("parent", "python", "docker")),
        (("excluded",), True, Owner("parent", ("parent",)), ()),
        (("excluded",), False, None, ()),
        (("active", "suppressed"), False, Owner("child", ("python",)), ()),
    ],
)
def test_ownership_truth_table(statuses, parent, expected, candidates):
    children = [
        _child(
            name,
            *((PATH,) if status != "excluded" else ()),
            excluded=(PATH,) if status == "excluded" else (),
            suppressed=(PATH,) if status == "suppressed" else (),
        )
        for name, status in zip(("python", "docker"), statuses)
    ]
    analysis = analyze_ownership(EMPTY, children, _files(PATH) if parent else {})
    assert {path: output.owner for path, output in analysis.by_path.items()} == (
        {PATH: expected} if expected else {}
    )
    assert [(issue.path, issue.candidates) for issue in analysis.conflicts] == (
        [(PATH, candidates)] if candidates else []
    )
    if not candidates:
        assert require_ownership_map(analysis) == analysis.by_path


@pytest.mark.parametrize(
    "rule, owner",
    [
        (RenderRule(), Owner("render", ("parent",))),
        (ConcatRule(("docker", "python")), Owner("concat", ("docker", "python"))),
        (PreferRule("docker"), Owner("prefer", ("docker",))),
    ],
)
def test_explicit_rule_resolves_parent_and_child_overlap(rule, owner):
    manifest = ComposeManifest(None, (), {PATH: rule})
    children = [_child("python", PATH), _child("docker", PATH, suppressed=(PATH,))]
    parent_files = _files(PATH)
    analysis = analyze_ownership(manifest, children, parent_files)
    output = require_ownership_map(analysis)[PATH]
    assert output.owner == owner == analysis.declared_rules[PATH]
    if isinstance(rule, ConcatRule):
        assert isinstance(output, ConcatOutput)
        assert output.rule is rule
        assert output.records[0] is children[1].files[PATH]
        assert output.records[1] is children[0].files[PATH]
    else:
        assert isinstance(output, CopyOutput)
        assert output.record is (
            parent_files[PATH]
            if isinstance(rule, RenderRule)
            else children[1].files[PATH]
        )


def test_aggregates_conflicts_and_reports_actionable_fixes():
    manifest = ComposeManifest(None, (), {"missing": RenderRule()})
    children = [
        _child(
            "python",
            "Makefile",
            "README.md",
            ".scaf/hidden",
            suppressed=(".scaf/hidden",),
        ),
        _child("docker", "Makefile"),
    ]
    analysis = analyze_ownership(
        manifest, children, _files("README.md", ".SCAF", "uncontested")
    )
    assert [issue.path for issue in analysis.conflicts] == [
        ".SCAF",
        ".scaf/hidden",
        "Makefile",
        "README.md",
        "missing",
    ]
    assert set(analysis.by_path) == {"uncontested"}
    assert analysis.by_path["uncontested"].owner == Owner("parent", ("parent",))
    with pytest.raises(ScafConflictError) as raised:
        require_ownership_map(analysis)
    message = str(raised.value)
    for issue in analysis.conflicts:
        assert issue.path in message
    for fragment in (
        "python",
        "docker",
        "compose:",
        "strategy: render",
        "suppress",
        "exclude",
        "reserved",
    ):
        assert fragment in message


def test_structural_conflicts_cover_casefold_groups_and_ancestor_files():
    analysis = analyze_ownership(
        EMPTY,
        [_child("python", "docs/page", "assets/logo", "assets/a/b", "STRASSE")],
        _files("DOCS", "assets", "Straße", "strasse", "assets-old/logo"),
    )
    assert {issue.path for issue in analysis.conflicts} == {"DOCS", "STRASSE", "assets"}
    with pytest.raises(ScafConflictError) as raised:
        require_ownership_map(analysis)
    for path in (
        "DOCS",
        "docs/page",
        "assets/logo",
        "assets/a/b",
        "STRASSE",
        "Straße",
        "strasse",
    ):
        assert path in str(raised.value)
    assert "assets-old/logo" not in str(raised.value)


@pytest.mark.parametrize(
    "target, other, structural_reason",
    [
        ("Docs", "docs/page", "directory prefix"),
        ("Docs", "Docs/page", "directory prefix"),
        ("Docs", "docs", "collide ignoring case"),
        (".scaf/state.json", "ordinary", "reserved"),
    ],
)
def test_invalid_rule_reports_both_source_and_structural_conflicts(
    target, other, structural_reason
):
    manifest = ComposeManifest(None, (), {target: PreferRule("python")})
    analysis = analyze_ownership(manifest, [_child("python")], _files(other))

    assert target not in analysis.by_path
    assert {issue.category for issue in analysis.conflicts} == {
        "validation",
        "conflict",
    }
    with pytest.raises(ScafConflictError) as raised:
        require_ownership_map(analysis)
    message = str(raised.value)
    assert target in message
    assert structural_reason in message
    assert "source 'python' is missing" in message


def test_ambiguous_pass_through_also_participates_in_structural_checks():
    analysis = analyze_ownership(
        EMPTY, [_child("python", "Docs"), _child("docker", "Docs")], _files("docs/page")
    )
    with pytest.raises(ScafConflictError) as raised:
        require_ownership_map(analysis)
    message = str(raised.value)
    assert "without a compose rule" in message
    assert "directory prefix of 'docs/page'" in message


def test_ignores_excluded_and_suppressed_only_paths_for_final_collisions():
    analysis = analyze_ownership(
        EMPTY,
        [_child("python", "DOCS", suppressed=("DOCS",), excluded=(".scaf/hidden",))],
        _files("docs/page", "nested/.scaf/okay"),
    )
    assert set(require_ownership_map(analysis)) == {"docs/page", "nested/.scaf/okay"}


def test_reports_all_invalid_sources_without_classifying_a_rule_as_owned():
    manifest = ComposeManifest(
        None,
        (),
        {
            "a": RenderRule(),
            "b": ConcatRule(("python", "docker")),
            "c": PreferRule("unknown"),
        },
    )
    children = [_child("python", excluded=("b",)), _child("docker")]
    analysis = analyze_ownership(manifest, children, {})
    assert not analysis.by_path
    assert [(issue.path, issue.candidates) for issue in analysis.conflicts] == [
        ("a", ("parent",)),
        ("b", ("python",)),
        ("b", ("docker",)),
        ("c", ("unknown",)),
    ]
    with pytest.raises(ScafValidationError) as raised:
        require_ownership_map(analysis)
    for fragment in (
        "parent",
        "render",
        "concat",
        "prefer",
        "python",
        "docker",
        "excluded",
        "unknown",
    ):
        assert fragment in str(raised.value)
