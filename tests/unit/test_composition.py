from pathlib import Path

import pytest

from scaf_cli.composition import compose_files
from scaf_cli.copier_render import ChildRender
from scaf_cli.errors import ScafValidationError
from scaf_cli.inventory import FileRecord
from scaf_cli.manifest import ComposeManifest, ConcatRule, PreferRule, RenderRule
from scaf_cli.ownership import Owner, analyze_ownership, require_ownership_map
from scaf_cli.sources import ResolvedSource

PATH = "shared"
SOURCE = ResolvedSource("local", "local", Path("/child"), None, "branch", "main", "abc")


def _assemble(manifest, children, parent):
    ownership = require_ownership_map(analyze_ownership(manifest, children, parent))
    return compose_files(ownership, manifest, children, parent)


@pytest.mark.parametrize(
    "kind, content", [("text", b"hello\r\n"), ("binary", b"\xff\x00")]
)
def test_render_preserves_parent_bytes_and_mode(kind, content):
    manifest = ComposeManifest(None, (), {PATH: RenderRule()})
    parent = {PATH: FileRecord(PATH, content, 0o751, kind)}
    assert _assemble(manifest, [], parent) == parent


def test_compose_render_rejects_missing_parent_output():
    manifest = ComposeManifest(None, (), {PATH: RenderRule()})
    with pytest.raises(ScafValidationError, match="render.*shared.*parent"):
        compose_files({PATH: Owner("render", ("parent",))}, manifest, [], {})


@pytest.mark.parametrize(
    "dedupe, bodies, header, expected",
    [
        (
            False,
            (b"docker\r\nsame", b"same\npython\r"),
            None,
            b"docker\r\nsame|same\npython\r",
        ),
        (False, (b"docker\r\n", b"python"), "HEADER\n", b"HEADER\ndocker\r\n|python"),
        (
            True,
            (b"dup\r\ndocker\r\ndup\n", b"dup\npython\ndocker"),
            "dup\r\n",
            b"dup\r\ndup\r\ndocker\r\n|python\n",
        ),
        (True, (b"first", b"first\n"), None, b"first|"),
    ],
)
def test_concat_preserves_order_and_deduplicates_only_source_bodies(
    dedupe, bodies, header, expected
):
    manifest = ComposeManifest(
        None, (), {PATH: ConcatRule(("docker", "python"), "|", dedupe, header)}
    )
    children = [
        ChildRender(
            "python",
            SOURCE,
            {},
            {PATH: FileRecord(PATH, bodies[1], 0o700, "text")},
            (),
            (),
            (),
        ),
        ChildRender(
            "docker",
            SOURCE,
            {},
            {PATH: FileRecord(PATH, bodies[0], 0o755, "text")},
            (),
            (PATH,),
            (),
        ),
    ]
    assert _assemble(manifest, children, {}) == {
        PATH: FileRecord(PATH, expected, 0o644, "text")
    }


@pytest.mark.parametrize("strategy", ["concat", "prefer"])
@pytest.mark.parametrize("state", ["unknown", "missing", "excluded"])
def test_compose_rejects_unavailable_child_sources(strategy, state):
    rule = ConcatRule(("python",)) if strategy == "concat" else PreferRule("python")
    manifest = ComposeManifest(None, (), {PATH: rule})
    children = (
        []
        if state == "unknown"
        else [
            ChildRender(
                "python", SOURCE, {}, {}, (PATH,) if state == "excluded" else (), (), ()
            ),
        ]
    )
    with pytest.raises(
        ScafValidationError, match=rf"{strategy}.*shared.*python.*{state}"
    ):
        compose_files({PATH: Owner(strategy, ("python",))}, manifest, children, {})


def test_concat_reports_binary_source_before_and_during_composition():
    manifest = ComposeManifest(None, (), {PATH: ConcatRule(("assets",))})
    child = ChildRender(
        "assets",
        SOURCE,
        {},
        {PATH: FileRecord(PATH, b"\xff", 0o644, "binary")},
        (),
        (),
        (),
    )
    analysis = analyze_ownership(manifest, [child], {})
    assert not analysis.by_path
    with pytest.raises(ScafValidationError, match="concat.*shared.*assets.*binary"):
        require_ownership_map(analysis)
    with pytest.raises(ScafValidationError, match="concat.*shared.*assets.*binary"):
        compose_files({PATH: Owner("concat", ("assets",))}, manifest, [child], {})


@pytest.mark.parametrize(
    "kind, content", [("text", b"hello\r\n"), ("binary", b"\xff\x00")]
)
def test_prefer_preserves_suppressed_source_bytes_and_mode(kind, content):
    manifest = ComposeManifest(None, (), {PATH: PreferRule("assets")})
    chosen = {PATH: FileRecord(PATH, content, 0o755, kind)}
    children = [
        ChildRender(
            "other",
            SOURCE,
            {},
            {PATH: FileRecord(PATH, b"other", 0o644, "text")},
            (),
            (),
            (),
        ),
        ChildRender("assets", SOURCE, {}, chosen, (), (PATH,), ()),
    ]
    assert _assemble(manifest, children, {}) == chosen


def test_uncontested_files_pass_through_unchanged():
    manifest = ComposeManifest(None, (), {})
    parent = {"notes": FileRecord("notes", b"hello\r\n", 0o640, "text")}
    files = {"logo": FileRecord("logo", b"\xff\x00", 0o750, "binary")}
    child = ChildRender("assets", SOURCE, {}, files, (), (), ())
    assert _assemble(manifest, [child], parent) == parent | files
