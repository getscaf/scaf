import pytest

from scaf_cli.errors import ScafValidationError
from scaf_cli.manifest import (
    ConcatRule,
    DependencySpec,
    PreferRule,
    RenderRule,
    load_manifest,
    parse_manifest,
)
from scaf_cli.paths import RootGlob


@pytest.mark.parametrize(
    ("yaml_text", "message"),
    [
        ("unknown: true", "Unknown scaf.yaml field"),
        ("dependencies: [{name: python}]", "repo"),
        (
            "dependencies: [{name: python, repo: a}, {name: python, repo: b}]",
            "Duplicate dependency name 'python'",
        ),
        (
            "dependencies: [{name: Parent, repo: a}]",
            "reserved child name 'Parent'",
        ),
        (
            "dependencies: [{name: items, repo: a}]",
            "reserved child name 'items'",
        ),
        (
            "dependencies: [{name: python, repo: a}, {name: Python, repo: b}]",
            "Duplicate dependency name 'Python'",
        ),
        (
            "dependencies: [{name: python, repo: a}]\ncompose:\n  x:\n    strategy: concat",
            "sources",
        ),
        (
            "dependencies: [{name: python, repo: a}]\ncompose:\n  x:\n    strategy: prefer\n    source: missing",
            "unknown child 'missing'",
        ),
        (
            "dependencies: []\ncompose:\n  /absolute:\n    strategy: render",
            "compose path",
        ),
        (
            'dependencies: []\ncompose:\n  "**/README.md":\n    strategy: render',
            "literal path",
        ),
        ("dependencies: [", "Invalid scaf.yaml"),
        ("bad_date: 2026-02-31", "Invalid scaf.yaml"),
        ("[]", "scaf.yaml must be a mapping"),
        ("dependencies: {}", "dependencies must be a list"),
        ("dependencies: [python]", "dependency must be a mapping"),
        ("dependencies: [{repo: a}]", "name"),
        ("dependencies: [{name: python, repo: 42}]", "repo"),
        ("dependencies: [{name: python, repo: a, ref: null}]", "ref"),
        (
            "dependencies: [{name: python, repo: a, version: v1}]",
            "Unknown dependency field",
        ),
        ("dependencies: [{name: python, repo: a, answers: []}]", "answers"),
        ("dependencies: [{name: python, repo: a, answers: {1: true}}]", "answers"),
        ("dependencies: [{name: python, repo: a, context: '*.md'}]", "context"),
        ("dependencies: [{name: python, repo: a, exclude: ['../docs']}]", "exclude"),
        ("compose: []", "compose must be a mapping"),
        ("compose: {x: render}", "compose rule"),
        ("compose: {x: {strategy: merge}}", "Unknown compose strategy"),
        ("compose: {x: {}}", "strategy"),
        ("compose: {x: {strategy: render, source: child}}", "Unknown render field"),
        (
            "compose: {x: {strategy: concat, sources: [], source: child}}",
            "Unknown concat field",
        ),
        ("compose: {x: {strategy: prefer, sources: [child]}}", "Unknown prefer field"),
        ("compose: {x: {strategy: concat, sources: []}}", "sources"),
        ("compose: {x: {strategy: concat, sources: missing}}", "sources"),
        (
            "compose: {x: {strategy: concat, sources: [missing]}}",
            "unknown child 'missing'",
        ),
        ("compose: {x: {strategy: prefer}}", "source"),
        ("compose: {x: {strategy: prefer, source: 1}}", "source"),
        ('compose: {"README?.md": {strategy: render}}', "literal path"),
        (
            "compose: {'./.scaf/answers/parent.yml': {strategy: render}}",
            r"reserved.*\.scaf",
        ),
        ("compose: {.SCAF: {strategy: render}}", r"reserved.*\.scaf"),
        ("compose: {.GiT/config: {strategy: render}}", r"reserved.*\.git"),
        (
            "compose: {x: {strategy: render}, './x': {strategy: render}}",
            "Duplicate compose path",
        ),
    ],
)
def test_rejects_invalid_manifest(yaml_text, message):
    with pytest.raises(ScafValidationError, match=message):
        parse_manifest(yaml_text, "1.26.2")


@pytest.mark.parametrize(
    ("yaml_text", "key"),
    [
        ("_min_scaf_version: 99.0.0\n_min_scaf_version: 1.26.2", "_min_scaf_version"),
        ("compose: {x: {strategy: merge, strategy: render}}", "strategy"),
        ("compose: {x: {<<: {strategy: merge, strategy: render}}}", "strategy"),
        ("compose: {x: {<<: {}, <<: {strategy: render}}}", "<<"),
    ],
    ids=["minimum-version", "strategy", "within-merged-mapping", "merge-key"],
)
def test_rejects_duplicate_yaml_keys(yaml_text, key):
    with pytest.raises(ScafValidationError, match=f"Duplicate YAML key '{key}'"):
        parse_manifest(yaml_text, "1.26.2")


def test_allows_yaml_merge_overrides():
    manifest = parse_manifest(
        "dependencies: [{name: python, repo: a, answers: "
        "{defaults: &defaults {<<: {setting: base}, setting: default}, "
        "config: {<<: *defaults, setting: custom}}}]",
        "1.26.2",
    )

    assert manifest.dependencies[0].answers == {
        "defaults": {"setting": "default"},
        "config": {"setting": "custom"},
    }


def test_rejects_excessive_yaml_nesting():
    yaml_text = "dependencies: " + "[" * 600 + "]" * 600

    with pytest.raises(ScafValidationError, match="nesting is too deep"):
        parse_manifest(yaml_text, "1.26.2")


@pytest.mark.parametrize(
    "name", ["foo-bar", "0python", "with space", "a.b", "café", ""]
)
def test_rejects_unsafe_child_identifiers(name):
    with pytest.raises(ScafValidationError, match="Invalid dependency name"):
        parse_manifest(f'dependencies: [{{name: "{name}", repo: a}}]', "1.26.2")


@pytest.mark.parametrize(
    "field_value", ["separator: 1", "dedupe_lines: 1", "header: false"]
)
def test_concat_options_require_exact_types(field_value):
    yaml_text = (
        "dependencies: [{name: python, repo: a}]\n"
        f"compose: {{x: {{strategy: concat, sources: [python], {field_value}}}}}"
    )
    field = field_value.split(":")[0]
    with pytest.raises(ScafValidationError, match=field):
        parse_manifest(yaml_text, "1.26.2")


@pytest.mark.parametrize(
    ("required", "message"),
    [
        ('"1.26.3"', "requires Scaf 1.26.3"),
        ('"1.26"', "SemVer 2.0.0 string"),
        ("1.26", "SemVer 2.0.0 string"),
        ("null", "SemVer 2.0.0 string"),
    ],
)
def test_checks_minimum_version_before_schema_errors(required, message):
    with pytest.raises(ScafValidationError, match=message):
        parse_manifest(f"_min_scaf_version: {required}\nunknown: true", "1.26.2")


def test_normalizes_manifest_in_declaration_order():
    manifest = parse_manifest(
        r"""
_min_scaf_version: "1.26.2+template"
dependencies:
  - name: python
    repo: gh:getscaf/copier-python
    ref: refs/tags/v1.0.3
    answers:
      project_name: "{{ project_name }}"
      publish: false
      tags: [one, two]
    exclude: ["./tmp/**"]
    suppress: [README.md]
    context: ["./docs/*.md"]
  - name: assets
    repo: ../assets
compose:
  "./frontend/pages/content/[[...slug]].tsx": {strategy: render}
  ".gitignore":
    strategy: concat
    sources: [assets, python]
    separator: "\n"
    dedupe_lines: true
    header: "# Generated\n"
  favicon.ico: {strategy: prefer, source: assets}
  defaults: {strategy: concat, sources: [python]}
""",
        "1.26.2",
    )

    assert manifest.minimum_scaf_version == "1.26.2+template"
    assert manifest.dependencies == (
        DependencySpec(
            name="python",
            repo="gh:getscaf/copier-python",
            ref="refs/tags/v1.0.3",
            answers={
                "project_name": "{{ project_name }}",
                "publish": False,
                "tags": ["one", "two"],
            },
            exclude=(RootGlob("tmp/**", ("tmp", "**")),),
            suppress=(RootGlob("README.md", ("README.md",)),),
            context=(RootGlob("docs/*.md", ("docs", "*.md")),),
        ),
        DependencySpec("assets", "../assets", None, {}, (), (), ()),
    )
    assert list(manifest.compose.items()) == [
        ("frontend/pages/content/[[...slug]].tsx", RenderRule()),
        (".gitignore", ConcatRule(("assets", "python"), "\n", True, "# Generated\n")),
        ("favicon.ico", PreferRule("assets")),
        ("defaults", ConcatRule(("python",), "\n\n", False, None)),
    ]
    assert [rule.strategy for rule in manifest.compose.values()] == [
        "render",
        "concat",
        "prefer",
        "concat",
    ]


@pytest.mark.parametrize("field", ["header", "separator"])
def test_concat_rejects_yaml_surrogate_escape(field):
    yaml_text = rf"""
dependencies: [{{name: python, repo: local}}]
compose:
  combined.txt:
    strategy: concat
    sources: [python]
    {field}: "\uD800"
"""
    with pytest.raises(ScafValidationError, match=rf"combined\.txt.*{field}.*UTF-8"):
        parse_manifest(yaml_text, "1.26.2")


def test_parsed_manifest_mappings_are_read_only():
    manifest = parse_manifest("dependencies: [{name: python, repo: a}]", "1.26.2")

    with pytest.raises(TypeError):
        manifest.dependencies[0].answers["project_name"] = "changed"
    with pytest.raises(TypeError):
        manifest.compose["x"] = RenderRule()


def test_loads_manifest_from_root_as_utf8(tmp_path):
    (tmp_path / "scaf.yaml").write_text(
        'compose: {"café.md": {strategy: render}}', encoding="utf-8"
    )

    manifest = load_manifest(tmp_path, "1.26.2")

    assert manifest.minimum_scaf_version is None
    assert manifest.dependencies == ()
    assert manifest.compose == {"café.md": RenderRule()}


def test_load_rejects_non_utf8_manifest(tmp_path):
    (tmp_path / "scaf.yaml").write_bytes(b"\xff")

    with pytest.raises(ScafValidationError, match=r"scaf\.yaml"):
        load_manifest(tmp_path, "1.26.2")
