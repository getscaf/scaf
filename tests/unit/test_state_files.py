import json
from types import MappingProxyType

import pytest
import yaml
from support.git_repositories import commit_files, init_repository
from support.transaction_projects import load_project_state

from scaf_cli.answers import storable_answers
from scaf_cli.errors import ScafValidationError
from scaf_cli.inventory import FileRecord
from scaf_cli.manifest import parse_manifest
from scaf_cli.ownership import Owner
from scaf_cli.sources import ResolutionWorkspace, ResolvedSource
from scaf_cli.staging import write_candidate
from scaf_cli.state_files import build_project_state

COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def candidate(tmp_path):
    manifest = parse_manifest(
        """
_min_scaf_version: 1.0.0
dependencies:
  - name: tools
    repo: gh:example/tools
    ref: main
    answers: {token: '{{ password }}'}
    exclude: [./excluded/**]
    suppress: [tools.bin]
    context: ['**/*.md']
compose:
  ./README.md: {strategy: render}
  tools.bin: {strategy: prefer, source: tools}
  notes.md: {strategy: concat, sources: [tools]}
""",
        "1.26.2",
    )
    parent = ResolvedSource(
        "./parent",
        "/canonical/parent",
        tmp_path / "parent-clone",
        None,
        "omitted",
        "v1.0.0",
        COMMIT,
    )
    child = ResolvedSource(
        "gh:example/tools",
        "https://github.com/example/tools.git",
        tmp_path / "child-clone",
        "main",
        "branch",
        "main",
        COMMIT,
    )
    files = {
        "tools.bin": FileRecord("tools.bin", b"\xff", 0o100750, "binary"),
        "README.md": FileRecord("README.md", b"text\n", 0o644, "text"),
    }
    answers = {
        "parent": storable_answers(
            {"name": "example", "password": "parent-secret"}, frozenset({"password"})
        ),
        "tools": storable_answers(
            {"enabled": True, "key": "child-secret", "token": "parent-secret"},
            frozenset({"key", "token"}),
        ),
    }
    state = build_project_state(
        manifest,
        parent,
        {"tools": child},
        answers,
        {
            "tools.bin": Owner("prefer", ("tools",)),
            "README.md": Owner("render", ("parent",)),
        },
        files,
        classifications={
            "tools": {"excluded": ("excluded/a.txt",), "suppressed": ("tools.bin",)}
        },
    )
    write_candidate(tmp_path, MappingProxyType(files), state)
    return tmp_path, state


def test_state_serializes_normalized_manifest_and_canonical_locks(candidate):
    root, _ = candidate
    metadata = root / ".scaf"
    lock = yaml.safe_load((metadata / "lock.yml").read_text())
    assert lock == {
        "schema_version": 1,
        "parent": {
            "repo": "/canonical/parent",
            "requested_ref": None,
            "selector_kind": "omitted",
            "selected_ref": "v1.0.0",
            "commit": COMMIT,
        },
        "children": {
            "tools": {
                "repo": "https://github.com/example/tools.git",
                "requested_ref": "main",
                "selector_kind": "branch",
                "selected_ref": "main",
                "commit": COMMIT,
            }
        },
    }
    assert yaml.safe_load((metadata / "manifest.yml").read_text()) == {
        "schema_version": 1,
        "parent": {"repo": "./parent", "requested_ref": None},
        "_min_scaf_version": "1.0.0",
        "dependencies": [
            {
                "name": "tools",
                "repo": "gh:example/tools",
                "ref": "main",
                "answers": {"token": "{{ password }}"},
                "exclude": ["excluded/**"],
                "suppress": ["tools.bin"],
                "context": ["**/*.md"],
            }
        ],
        "classifications": {
            "tools": {"excluded": ["excluded/a.txt"], "suppressed": ["tools.bin"]}
        },
        "compose": {
            "README.md": {"strategy": "render"},
            "notes.md": {
                "strategy": "concat",
                "sources": ["tools"],
                "separator": "\n\n",
                "dedupe_lines": False,
                "header": None,
            },
            "tools.bin": {"strategy": "prefer", "source": "tools"},
        },
    }
    assert (
        (metadata / "lock.yml").read_text().startswith("schema_version: 1\nparent:\n")
    )


@pytest.mark.parametrize(
    "absolute", [False, True], ids=["relative", "absolute-symlink"]
)
def test_manifest_serializes_resolver_child_locator(
    tmp_path, isolate_git_config, absolute
):
    root = tmp_path.resolve()
    repo = init_repository(root / "child")
    commit_files(repo, {"copier.yaml": "{}\n"}, "child template")
    if absolute:
        alias = root / "alias"
        alias.symlink_to(repo, target_is_directory=True)
        requested_locator, expected_locator = str(alias), str(repo)
    else:
        (root / "x").mkdir()
        requested_locator, expected_locator = "./x/../child", "child"

    manifest = parse_manifest(
        yaml.safe_dump(
            {"dependencies": [{"name": "tools", "repo": requested_locator}]}
        ),
        "1.26.2",
    )
    parent = ResolvedSource(str(root), str(root), root, None, "omitted", "HEAD", COMMIT)
    with ResolutionWorkspace(root / "workspace") as workspace:
        child = workspace.resolve(manifest.dependencies[0].repo, None, root)
        state = build_project_state(
            manifest,
            parent,
            {"tools": child},
            {"parent": {}, "tools": {}},
            {},
            {},
            classifications={"tools": {"excluded": (), "suppressed": ()}},
        )
        write_candidate(root, {}, state)

    metadata = root / ".scaf"
    snapshot = yaml.safe_load((metadata / "manifest.yml").read_text())
    lock = yaml.safe_load((metadata / "lock.yml").read_text())
    assert snapshot["dependencies"][0]["repo"] == expected_locator
    assert lock["children"]["tools"]["repo"] == str(repo)


def test_state_stores_only_safe_answers_and_no_internal_artifacts(candidate):
    root, _ = candidate
    metadata = root / ".scaf"
    assert yaml.safe_load((metadata / "answers/parent.yml").read_text()) == {
        "name": "example"
    }
    assert yaml.safe_load((metadata / "answers/tools.yml").read_text()) == {
        "enabled": True
    }
    assert {path.name for path in metadata.iterdir()} == {
        ".gitignore",
        "manifest.yml",
        "lock.yml",
        "answers",
        "state.json",
    }
    assert not (root / ".copier-answers.yml").exists()


def test_managed_state_records_sorted_paths_exact_hashes_and_modes(candidate):
    root, _ = candidate
    payload = (root / ".scaf/state.json").read_text()
    expected = {
        "schema_version": 1,
        "files": [
            {
                "path": "README.md",
                "owner": "render",
                "sources": [],
                "sha256": "b9e68e1bea3e5b19ca6b2f98b73a54b73daafaa250484902e09982e07a12e733",
                "mode": 420,
                "executable": False,
                "kind": "text",
            },
            {
                "path": "tools.bin",
                "owner": "prefer",
                "sources": ["tools"],
                "sha256": "a8100ae6aa1940d0b663bb31cd466142ebbdbd5187131b92d93818987832eb89",
                "mode": 493,
                "executable": True,
                "kind": "binary",
            },
        ],
    }
    assert payload == json.dumps(expected, indent=2, sort_keys=True) + "\n"


def test_load_round_trips_state(candidate):
    root, state = candidate
    assert load_project_state(root) == state


@pytest.mark.parametrize(
    "name",
    [
        "manifest.yml",
        "lock.yml",
        "state.json",
        "answers/parent.yml",
        "answers/tools.yml",
    ],
)
def test_load_rejects_missing_metadata(candidate, name):
    root, _ = candidate
    (root / ".scaf" / name).unlink()
    with pytest.raises(ScafValidationError, match=name):
        load_project_state(root)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("lock.yml", "["),
        ("manifest.yml", "schema_version: 1\nschema_version: 2\n"),
        ("answers/tools.yml", "cycle: &loop [*loop]\n"),
        ("answers/parent.yml", "[]"),
        ("state.json", "{"),
    ],
)
def test_load_rejects_malformed_state(candidate, name, text):
    root, _ = candidate
    (root / ".scaf" / name).write_text(text)
    with pytest.raises(ScafValidationError, match=name):
        load_project_state(root)


@pytest.mark.parametrize("name", ["manifest.yml", "lock.yml", "state.json"])
@pytest.mark.parametrize("version", [2, True])
def test_load_rejects_unknown_schema_version(candidate, name, version):
    root, _ = candidate
    path = root / ".scaf" / name
    data = yaml.safe_load(path.read_text())
    data["schema_version"] = version
    path.write_text(json.dumps(data))
    with pytest.raises(ScafValidationError, match="schema_version"):
        load_project_state(root)


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "./README.md",
        "readme.md",
        "readme.md/nested",
        "/file",
        "../file",
        "file\\name",
        "nul\x00file",
        ".scaf",
        ".Scaf/lock.yml",
        ".GiT/config",
    ],
)
def test_load_rejects_duplicate_or_unsafe_managed_paths(candidate, path):
    root, _ = candidate
    state = root / ".scaf/state.json"
    data = json.loads(state.read_text())
    data["files"][1]["path"] = path
    state.write_text(json.dumps(data))
    with pytest.raises(ScafValidationError, match="path"):
        load_project_state(root)


def test_load_rejects_answer_path_injected_in_manifest(candidate):
    root, _ = candidate
    manifest = root / ".scaf/manifest.yml"
    manifest.write_text(manifest.read_text().replace("name: tools", "name: ../tools"))
    with pytest.raises(ScafValidationError, match="dependency name"):
        load_project_state(root)


def test_load_rejects_symlinked_metadata(candidate):
    root, _ = candidate
    lock = root / ".scaf/lock.yml"
    other = root / "elsewhere.yml"
    lock.rename(other)
    lock.symlink_to(other)
    with pytest.raises(ScafValidationError, match="lock.yml"):
        load_project_state(root)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("mode", True),
        ("sha256", "abcd"),
        ("executable", True),
        ("kind", "other"),
        ("owner", "other"),
        ("sources", "tools"),
    ],
)
def test_load_rejects_invalid_managed_file_fields(candidate, field, value):
    root, _ = candidate
    state = root / ".scaf/state.json"
    data = json.loads(state.read_text())
    data["files"][0][field] = value
    state.write_text(json.dumps(data))
    with pytest.raises(ScafValidationError, match=field):
        load_project_state(root)


def test_parent_only_lock_writes_empty_children(tmp_path):
    parent = ResolvedSource(
        "./parent",
        "/canonical/parent",
        tmp_path / "parent-clone",
        None,
        "omitted",
        "v1.0.0",
        COMMIT,
    )
    state = build_project_state(
        parse_manifest("{}", "1.26.2"),
        parent,
        {},
        {"parent": {}},
        {},
        {},
        classifications={},
    )
    write_candidate(tmp_path, {}, state)
    assert (
        (tmp_path / ".scaf/lock.yml").read_text()
        == f"""schema_version: 1
parent:
  repo: /canonical/parent
  requested_ref: null
  selector_kind: omitted
  selected_ref: v1.0.0
  commit: {COMMIT}
children: {{}}
"""
    )
