import hashlib
import json
import os
import stat
import subprocess
import sys
import unicodedata

import pytest
import yaml
from copier import Worker
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, create_tag, git
from support.transaction_projects import load_project_state, snapshot
from support.update_projects import create_project, fail_if_called, make_parent

from scaf_cli import transaction_fs, transactions
from scaf_cli.cli import main
from scaf_cli.git_client import GitClient

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
    ),
    pytest.mark.usefixtures("update_scratch"),
]


def _model_case_insensitive_name(monkeypatch, project, name):
    """Resolve descriptor-relative lookups while listdir reports the real name."""
    identity = project.stat()
    read_stat, open_file, unlink, replace = os.lstat, os.open, os.unlink, os.replace

    def resolve(component, fd):
        if (
            component == name
            and fd is not None
            and os.path.samestat(os.fstat(fd), identity)
            and name.upper() in os.listdir(project)
        ):
            return name.upper()
        return component

    def lstat(name, *, dir_fd=None):
        return read_stat(resolve(name, dir_fd), dir_fd=dir_fd)

    def open_at(name, *args, dir_fd=None):
        return open_file(resolve(name, dir_fd), *args, dir_fd=dir_fd)

    def unlink_at(name, *, dir_fd=None):
        return unlink(resolve(name, dir_fd), dir_fd=dir_fd)

    def replace_at(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        return replace(
            src, resolve(dst, dst_dir_fd), src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd
        )

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "open", open_at)
    monkeypatch.setattr(os, "unlink", unlink_at)
    monkeypatch.setattr(os, "replace", replace_at)


def _model_normalizing_names(monkeypatch, project):
    """List project names in NFD, with both spellings resolving to the NFC entry."""
    listdir, lstat = os.listdir, os.lstat

    def in_project(fd):
        if not isinstance(fd, int):
            return False
        entry = os.fstat(fd)
        return any(
            os.path.samestat(entry, path.stat())
            for path in (project, project / "données")
            if path.is_dir()
        )

    def list_names(fd):
        names = listdir(fd)
        if in_project(fd):
            return [unicodedata.normalize("NFD", name) for name in names]
        return names

    def stat_name(name, *, dir_fd=None):
        if (
            isinstance(name, str)
            and not unicodedata.is_normalized("NFC", name)
            and in_project(dir_fd)
        ):
            name = unicodedata.normalize("NFC", name)
        return lstat(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "listdir", list_names)
    monkeypatch.setattr(os, "lstat", stat_name)


@pytest.mark.parametrize(
    "action", ["status", "add-file", "add-directory", "change", "delete"]
)
def test_normalized_project_names_are_not_aliases(
    tmp_path, monkeypatch, capsys, action
):
    filename = "café.txt"
    files = {"other": "stays"}
    if action not in {"add-file", "add-directory"}:
        files[filename] = "original"
    parent = make_parent(tmp_path / "parent", files=files)
    project = create_project(parent, monkeypatch)
    _model_normalizing_names(monkeypatch, project)

    capsys.readouterr()
    if action == "status":
        assert main(["status"]) == 0
        assert "modified locally" not in capsys.readouterr().out
        return

    changed_path = "données/child.txt" if action == "add-directory" else filename
    if action == "delete":
        (parent / "template" / filename).unlink()
        changes = {"template/new": "new"}
    else:
        changes = {f"template/{changed_path}": "candidate"}
    commit_files(parent, changes, "Change template")

    assert main(["update"]) == 0
    if action == "delete":
        assert not (project / changed_path).exists()
    else:
        assert (project / changed_path).read_text() == "candidate"
    assert list((project / ".scaf").glob("transactions/*")) == []
    capsys.readouterr()
    assert main(["status"]) == 0
    assert "modified locally" not in capsys.readouterr().out


@pytest.mark.parametrize("action", ["status", "unchanged", "delete"])
def test_case_only_local_rename_is_not_treated_as_unchanged(
    tmp_path, monkeypatch, capsys, action
):
    parent = make_parent(tmp_path / "parent", files={"notes.txt": "user notes"})
    project = create_project(parent, monkeypatch)
    (project / "notes.txt").rename(project / "NOTES.txt")
    _model_case_insensitive_name(monkeypatch, project, "notes.txt")
    capsys.readouterr()
    if action == "status":
        assert main(["status"]) == 0
        assert "'notes.txt': modified locally" in capsys.readouterr().out
    elif action == "unchanged":
        assert main(["update"]) == 0
    else:
        (parent / "template/notes.txt").unlink()
        commit_files(parent, {"template/other": "new file"}, "Remove notes")
        assert main(["update"]) == 2
        error = capsys.readouterr().err
        assert "ScafUpdateConflictError" in error
        assert "Changed locally, deleted in template" in error
    assert "notes.txt" not in os.listdir(project)
    assert (project / "NOTES.txt").read_text() == "user notes"


@pytest.mark.parametrize("action", ["status", "state-only", "keep", "write", "delete"])
@pytest.mark.parametrize(
    "names", [("notes.txt", "NOTES.txt"), ("café.txt", "cafe\u0301.txt")]
)
def test_managed_path_with_unmanaged_spelling_sibling(
    tmp_path, monkeypatch, capsys, action, names
):
    name, alias = names
    parent = make_parent(tmp_path / "parent", files={name: "managed notes"})
    project = create_project(parent, monkeypatch)
    managed = project / name
    sibling = project / alias
    try:
        with sibling.open("x") as output:
            output.write("unmanaged notes")
    except FileExistsError:
        pytest.skip("requires a filesystem that stores both spellings separately")

    capsys.readouterr()
    if action == "status":
        assert main(["status"]) == 0
        local = capsys.readouterr().out.split(
            "Local changes (potential update conflicts):\n"
        )[1]
        assert f"{name!r}: ambiguous with unmanaged sibling {alias!r}" in local
        return

    if action == "keep":
        managed.write_text("local edits")
    before = snapshot(project)
    paths_before = [(path.stat(), path.read_bytes()) for path in (managed, sibling)]
    changes = {"template/00-other": "candidate file"}
    if action == "delete":
        (parent / "template" / name).unlink()
    elif action == "write":
        changes[f"template/{name}"] = "candidate notes"
    commit_files(parent, changes, "Update template")

    if action in {"state-only", "keep"}:
        assert main(["update"]) == 0
        assert (project / "00-other").read_text() == "candidate file"
        for path, (previous_stat, previous_bytes) in zip(
            (managed, sibling), paths_before
        ):
            current_stat = path.stat()
            assert os.path.samestat(current_stat, previous_stat)
            assert current_stat.st_mtime_ns == previous_stat.st_mtime_ns
            assert current_stat.st_mode == previous_stat.st_mode
            assert path.read_bytes() == previous_bytes
    else:
        assert main(["update"]) == 2
        error = capsys.readouterr().err
        assert "ScafUpdateConflictError" in error
        assert repr(name) in error and repr(alias) in error
        assert snapshot(project) == before
        assert not (project / ".scaf/transactions").exists()


@pytest.mark.parametrize("command", ["status", "update"])
def test_managed_inspection_enumerates_each_directory_once(
    tmp_path, monkeypatch, command
):
    files = {
        f"{prefix}file-{i}": "contents" for prefix in ("", "nested/") for i in range(20)
    }
    parent = make_parent(tmp_path / "parent", files=files)
    project = create_project(parent, monkeypatch)
    directories = (project, project / "nested")
    identities = {path: path.stat() for path in directories}
    expected = {path.name: len(os.listdir(path)) for path in directories}
    enumerated = dict.fromkeys(expected, 0)
    listdir = os.listdir

    def count_entries(fd):
        names = listdir(fd)
        if isinstance(fd, int):
            entry = os.fstat(fd)
            for path, identity in identities.items():
                if os.path.samestat(entry, identity):
                    enumerated[path.name] += len(names)
        return names

    monkeypatch.setattr(os, "listdir", count_entries)
    assert main([command]) == 0
    assert enumerated == expected


@pytest.mark.parametrize("command", ["status", "update"])
def test_managed_inspection_refreshes_listing_after_unrelated_file_appears(
    tmp_path, monkeypatch, capsys, command
):
    parent = make_parent(
        tmp_path / "parent", files={"first.txt": "first", "second.txt": "second"}
    )
    project = create_project(parent, monkeypatch)
    unrelated = project / ".DS_Store"
    read_file_at = transaction_fs.read_file_at

    def add_unrelated_after_read(parent_fd, name, entry):
        result = read_file_at(parent_fd, name, entry)
        if name == "first.txt" and os.path.samestat(
            os.fstat(parent_fd), project.stat()
        ):
            unrelated.write_text("unmanaged")
        return result

    monkeypatch.setattr(transaction_fs, "read_file_at", add_unrelated_after_read)
    capsys.readouterr()
    assert main([command]) == 0
    assert unrelated.read_text() == "unmanaged"
    if command == "status":
        assert (
            "Local changes (potential update conflicts):\n  (none)\n"
            in capsys.readouterr().out
        )


@pytest.mark.parametrize(
    ("mutation", "path"), [("delete", "notes.txt"), ("write", "notes/file")]
)
def test_transaction_rejects_case_only_rename_after_prepare(
    tmp_path, monkeypatch, capsys, mutation, path
):
    name, _, child = path.partition("/")
    parent = make_parent(tmp_path / "parent", files={path: "user notes"})
    project = create_project(parent, monkeypatch)
    if mutation == "delete":
        (parent / "template" / path).unlink()
        changes = {"template/other": "new file"}
    else:
        changes = {f"template/{path}": "from template"}
    commit_files(parent, changes, "Change notes")
    _model_case_insensitive_name(monkeypatch, project, name)
    apply = transactions.apply_operation

    def rename_then_apply(root, identifier, op, progress):
        if op.path == path:
            assert op.kind == mutation
            (project / name).rename(project / name.upper())
        return apply(root, identifier, op, progress)

    monkeypatch.setattr(transactions, "apply_operation", rename_then_apply)
    capsys.readouterr()
    assert main(["update"]) == 2
    assert name.upper() in capsys.readouterr().err
    assert name not in os.listdir(project)
    assert (project / name.upper() / child).read_text() == "user notes"


def test_update_after_checkout_with_different_umask(tmp_path, monkeypatch, capsys):
    parent = make_parent(tmp_path / "parent", files={"file": "old", "other": "same"})
    old_umask = os.umask(0o002)
    try:
        project = create_project(parent, monkeypatch)
    finally:
        os.umask(old_umask)
    state_path = project / ".scaf/state.json"
    created_state = json.loads(state_path.read_text())
    for row in created_state["files"]:
        path = project / row["path"]
        assert stat.S_IMODE(path.stat().st_mode) == 0o664
        path.chmod(0o644)  # A Git checkout under umask 022.

    capsys.readouterr()
    assert main(["status"]) == 0
    assert "modified locally" not in capsys.readouterr().out
    assert all(row["mode"] == 0o644 for row in created_state["files"])

    # Projects created by old versions stored all permission bits.
    for row in created_state["files"]:
        row["mode"] = 0o664
    state_path.write_text(json.dumps(created_state))
    commit_files(parent, {"template/file": "new"}, "Refresh file")

    assert main(["update"]) == 0
    assert (project / "file").read_text() == "new"
    assert all(
        row["mode"] == 0o644 for row in json.loads(state_path.read_text())["files"]
    )


@pytest.mark.parametrize(
    ("live_mode", "candidate_executable", "expected_mode"),
    [
        (0o600, False, 0o600),
        (0o600, True, 0o700),
        (0o640, True, 0o750),
        (0o700, False, 0o600),
    ],
)
def test_update_preserves_live_permissions_on_replacement(
    tmp_path, monkeypatch, live_mode, candidate_executable, expected_mode
):
    parent = make_parent(tmp_path / "parent", files={"file": "old"})
    if live_mode & stat.S_IXUSR:
        (parent / "template/file").chmod(0o755)
        commit_files(parent, {}, "Make original file executable")
    project = create_project(parent, monkeypatch)
    target = project / "file"
    target.chmod(live_mode)

    source = parent / "template/file"
    source.chmod(0o755 if candidate_executable else 0o644)
    commit_files(parent, {"template/file": "new"}, "Refresh file and mode")

    old_umask = os.umask(0o022)
    try:
        assert main(["update"]) == 0
    finally:
        os.umask(old_umask)
    assert target.read_bytes() == b"new"
    assert stat.S_IMODE(target.stat().st_mode) == expected_mode


@pytest.mark.parametrize(
    "failure",
    [OSError("cannot start probe"), subprocess.CalledProcessError(1, [sys.executable])],
    ids=["start", "exit"],
)
def test_update_reports_umask_probe_failure(tmp_path, monkeypatch, capsys, failure):
    parent = make_parent(tmp_path / "parent")
    project = create_project(parent, monkeypatch)
    commit_files(parent, {"template/new-file": "new"}, "Add a managed file")
    before = snapshot(project)

    def fail_probe(_mode):
        raise failure

    monkeypatch.setattr(transactions, "creation_mode", fail_probe)
    capsys.readouterr()
    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert "ScafTransactionError:" in error and "umask" in error
    assert "Traceback" not in error
    assert snapshot(project) == before


def test_update_touches_more_directories_than_open_file_limit(tmp_path, monkeypatch):
    parent = make_parent(tmp_path / "parent")
    project = create_project(parent, monkeypatch)
    additions = {f"dir-{index:03}/file": "new" for index in range(96)}
    commit_files(
        parent,
        {f"template/{path}": body for path, body in additions.items()},
        "Add files in many directories",
    )

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import resource
from scaf_cli.cli import main

_, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (64, hard))
raise SystemExit(main(['update']))
""",
        ],
        cwd=project,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert all((project / path).read_text() == body for path, body in additions.items())
    assert not list((project / ".scaf/transactions").iterdir())


def test_update_does_not_replace_unchanged_managed_files(tmp_path, monkeypatch):
    create_copier_template(
        tmp_path / "child", {}, {"child.txt.jinja": "{{ _folder_name }}"}
    )
    parent = make_parent(
        tmp_path / "parent",
        manifest={"dependencies": [{"name": "tools", "repo": "../child"}]},
    )
    project = create_project(parent, monkeypatch)
    paths = [project / row.path for row in load_project_state(project).files]
    assert {path.name for path in paths} == {"child.txt", "parent.txt"}

    def identity():
        return [(entry.st_ino, entry.st_mtime_ns) for entry in map(os.stat, paths)]

    child_file = project / "child.txt"
    before = identity()
    child_contents = child_file.read_text()
    assert main(["update"]) == 0
    assert child_file.read_text() == child_contents == project.name
    assert identity() == before


def test_noop_update_preserves_metadata_identity_and_mode(tmp_path, monkeypatch):
    create_copier_template(tmp_path / "child", {}, {"child.txt": "child"})
    parent = make_parent(
        tmp_path / "parent",
        manifest={"dependencies": [{"name": "tools", "repo": "../child"}]},
    )
    old_umask = os.umask(0o002)
    try:
        project = create_project(parent, monkeypatch)
        metadata = project / ".scaf"
        paths = [
            metadata / name
            for name in (
                "manifest.yml",
                "lock.yml",
                "state.json",
                "answers/parent.yml",
                "answers/tools.yml",
            )
        ]

        def snapshot_metadata():
            return [
                (stat.S_IMODE(entry.st_mode), entry.st_mtime_ns, entry.st_ino)
                for entry in map(os.stat, paths)
            ]

        before = snapshot_metadata()
        assert all(mode == 0o664 for mode, _, _ in before)
        assert main(["update"]) == 0
        assert snapshot_metadata() == before
    finally:
        os.umask(old_umask)


def test_update_preserves_replaced_metadata_mode_and_uses_umask_for_new_answers(
    tmp_path, monkeypatch
):
    create_copier_template(tmp_path / "child", {}, {"child.txt": "child"})
    parent = make_parent(tmp_path / "parent")
    project = create_project(parent, monkeypatch)
    manifest = project / ".scaf/manifest.yml"
    manifest.chmod(0o640)
    before = manifest.read_bytes()
    commit_files(
        parent,
        {"scaf.yaml": "dependencies: [{name: tools, repo: ../child}]\n"},
        "Add a child",
    )

    old_umask = os.umask(0o002)
    try:
        assert main(["update"]) == 0
    finally:
        os.umask(old_umask)
    assert manifest.read_bytes() != before
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o640
    answers = project / ".scaf/answers/tools.yml"
    assert stat.S_IMODE(answers.stat().st_mode) == 0o664


def test_status_and_update_leave_git_checkout_clean(tmp_path, monkeypatch):
    parent = make_parent(tmp_path / "parent")
    project = create_project(parent, monkeypatch)
    git(project, "init", "--initial-branch=main")
    git(project, "config", "user.name", "Scaf Tests")
    git(project, "config", "user.email", "scaf-tests@example.invalid")
    git(project, "add", ".")
    git(project, "commit", "-m", "Initial project")

    for command in ("status", "update"):
        assert main([command]) == 0
        assert git(project, "status", "--porcelain") == ""

    assert git(project, "ls-files", ".scaf/.gitignore") == ".scaf/.gitignore"
    assert git(project, "check-ignore", ".scaf/transactions/probe") == (
        ".scaf/transactions/probe"
    )


@pytest.mark.parametrize(
    ("selector", "initial_tag", "new_tag", "tag_target", "selected", "content"),
    [
        ("main", None, None, None, "main", "new"),
        ("HEAD", None, None, None, "HEAD", "new"),
        (None, "v1.0.0", "v2.0.0", "new", "v2.0.0", "new"),
        (None, "v1.0.0", "1.0.0", "new", "v1.0.0", "old"),
        (None, "not-a-release", "v2.0.0rc1", "new", "HEAD", "new"),
        (None, None, "v2.0.0", "new", "v2.0.0", "new"),
        (None, None, "v2.0.0", "ancestor", "v2.0.0", "ancestor"),
        ("commit", None, None, None, "commit", "old"),
    ],
    ids=[
        "branch",
        "explicit-head",
        "higher-release",
        "equal-release",
        "tagless-head",
        "head-to-tag",
        "head-to-ancestor-tag",
        "pinned-commit",
    ],
)
def test_ref_movement(
    tmp_path, monkeypatch, selector, initial_tag, new_tag, tag_target, selected, content
):
    parent = make_parent(tmp_path / "parent", files={"output": "ancestor"})
    commits = {"ancestor": git(parent, "rev-parse", "HEAD")}
    commits["old"] = commit_files(parent, {"template/output": "old"}, "Second revision")
    if initial_tag:
        create_tag(parent, initial_tag, commits["old"], annotated=True)
    request = commits["old"] if selector == "commit" else selector
    project = create_project(
        parent, monkeypatch, *(["--vcs-ref", request] if request else [])
    )
    commits["new"] = commit_files(parent, {"template/output": "new"}, "Third revision")
    if new_tag:
        create_tag(parent, new_tag, commits[tag_target])

    assert main(["update"]) == 0
    assert (project / ".scaf/scaf.lock").is_file()
    assert (project / "output").read_text() == content
    state = load_project_state(project)
    assert state.lock["parent"]["commit"] == commits[content]
    assert state.lock["parent"]["selected_ref"] == (
        commits["old"] if selected == "commit" else selected
    )
    assert state.manifest["parent"]["requested_ref"] == request


@pytest.mark.parametrize(
    ("selector", "change", "override"),
    [
        (None, "move", None),
        (None, "delete", None),
        ("v1.0.0", "move", None),
        ("v1.0.0", "move", "refs/tags/v1.0.0"),
        ("v1.0.0", "replace with branch", None),
    ],
)
def test_previous_tag_is_immutable(
    tmp_path, monkeypatch, capsys, selector, change, override
):
    parent = make_parent(tmp_path / "parent", files={"output": "old"})
    first = git(parent, "rev-parse", "HEAD")
    create_tag(parent, "v1.0.0", first, annotated=True)
    project = create_project(
        parent, monkeypatch, *(["--vcs-ref", selector] if selector else [])
    )
    new = commit_files(parent, {"template/output": "new"}, "Update output")
    create_tag(parent, "v2.0.0", new)
    if change == "move":
        git(parent, "tag", "-f", "v1.0.0", new)
    else:
        git(parent, "tag", "-d", "v1.0.0")
        if change == "replace with branch":
            git(parent, "branch", "v1.0.0", new)
    before = snapshot(project)

    assert main(["update", *(["--vcs-ref", override] if override else [])]) == 2
    assert "ScafResolveError:" in capsys.readouterr().err
    assert snapshot(project) == before


def test_locked_parent_does_not_lose_its_tag_lock_if_path_becomes_symlink(
    tmp_path, monkeypatch, capsys
):
    parent = make_parent(tmp_path / "parent", files={"output": "old"})
    create_tag(parent, "v1.0.0", git(parent, "rev-parse", "HEAD"))
    project = create_project(parent, monkeypatch)
    relocated = parent.rename(tmp_path / "relocated")
    parent.symlink_to(relocated, target_is_directory=True)
    new = commit_files(relocated, {"template/output": "new"}, "Update output")
    git(relocated, "tag", "-f", "v1.0.0", new)
    before = snapshot(project)

    assert main(["update"]) == 2
    assert "ScafResolveError:" in capsys.readouterr().err
    assert snapshot(project) == before


def test_override_survives_only_successful_update(tmp_path, monkeypatch, capsys):
    parent = make_parent(tmp_path / "parent", files={"output": "old"})
    create_tag(parent, "v1.0.0", git(parent, "rev-parse", "HEAD"))
    project = create_project(parent, monkeypatch)
    new = commit_files(parent, {"template/output": "new"}, "Update output")
    create_tag(parent, "v2.0.0", new)
    before = snapshot(project)

    assert main(["update", "--vcs-ref", "no-such-ref"]) == 2
    assert "ScafResolveError:" in capsys.readouterr().err
    assert snapshot(project) == before
    git(parent, "tag", "-d", "v1.0.0")
    assert main(["update", "--vcs-ref", "refs/tags/v2.0.0"]) == 0
    create_tag(
        parent, "v3.0.0", commit_files(parent, {"template/output": "third"}, "Third")
    )
    assert main(["update"]) == 0
    state = load_project_state(project)
    assert state.manifest["parent"]["requested_ref"] == "refs/tags/v2.0.0"
    assert state.lock["parent"]["commit"] == new
    assert (project / "output").read_text() == "new"


def test_candidate_parent_must_still_be_compose(tmp_path, monkeypatch, capsys):
    parent = make_parent(tmp_path / "parent", files={"output": "old"})
    project = create_project(parent, monkeypatch)
    git(parent, "rm", "scaf.yaml")
    git(parent, "commit", "-m", "Remove Compose manifest")
    before = snapshot(project)

    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert "ScafValidationError:" in error and "scaf.yaml" in error
    assert snapshot(project) == before


@pytest.mark.parametrize("remote", [False, True], ids=["local-alias", "file-url"])
def test_same_child_repository_verifies_old_omitted_tag(
    tmp_path, monkeypatch, capsys, remote
):
    child = create_copier_template(tmp_path / "child", {}, {"child.txt": "old"})
    first = git(child, "rev-parse", "HEAD")
    create_tag(child, "v1.0.0", first)
    if remote:
        locator = child.as_uri().replace("file://", "file://old-user@localhost")
        replacement = locator.replace("old-user", "new-user")
    else:
        locator, replacement = "../child", "../alias"
        (tmp_path / "alias").symlink_to(child, target_is_directory=True)
    parent = make_parent(
        tmp_path / "parent",
        manifest={"dependencies": [{"name": "tool", "repo": locator}]},
    )
    project = create_project(parent, monkeypatch)
    commit_files(
        parent,
        {
            "scaf.yaml": yaml.safe_dump(
                {"dependencies": [{"name": "tool", "repo": replacement}]}
            )
        },
        "Use the same repository with a different spelling or userinfo",
    )
    new = commit_files(child, {"child.txt": "new"}, "Produce new child output")
    create_tag(child, "v2.0.0", new)
    git(child, "tag", "-f", "v1.0.0", new)
    before = snapshot(project)
    cloned_children = []
    clone = GitClient.clone

    def count_child_fetches(client, locator, destination):
        if locator in (str(child), replacement):
            cloned_children.append(locator)
        clone(client, locator, destination)

    monkeypatch.setattr(GitClient, "clone", count_child_fetches)
    assert main(["update"]) == 2
    assert "ScafResolveError:" in capsys.readouterr().err
    assert snapshot(project) == before

    git(child, "tag", "-f", "v1.0.0", first)
    cloned_children.clear()
    assert main(["update"]) == 0
    assert len(cloned_children) == 1
    assert load_project_state(project).lock["children"]["tool"]["commit"] == new
    assert (project / "child.txt").read_text() == "new"


def test_candidate_can_replace_children_and_compose_policy(tmp_path, monkeypatch):
    old = create_copier_template(tmp_path / "old", {}, {"shared": "old"})
    create_tag(old, "v1.0.0", git(old, "rev-parse", "HEAD"))
    create_copier_template(tmp_path / "retired", {}, {"retired": "remove"})
    parent = make_parent(
        tmp_path / "parent",
        manifest={
            "dependencies": [
                {"name": "primary", "repo": "../old"},
                {"name": "retired", "repo": "../retired"},
            ]
        },
    )
    project = create_project(parent, monkeypatch)
    git(old, "tag", "-d", "v1.0.0")
    for name, text in [("replacement", "replacement"), ("added", "added")]:
        child = create_copier_template(tmp_path / name, {}, {"shared": text})
        create_tag(child, "v1.0.0", git(child, "rev-parse", "HEAD"))
    commit_files(
        parent,
        {
            "scaf.yaml": """dependencies:
  - {name: primary, repo: ../replacement}
  - {name: secondary, repo: ../added, ref: v1.0.0}
compose:
  shared: {strategy: concat, sources: [secondary, primary], separator: '|'}
"""
        },
        "Replace the primary child and join child files",
    )

    assert main(["update"]) == 0
    assert (project / "shared").read_text() == "added|replacement"
    assert not (project / "retired").exists()
    assert not (project / ".scaf/answers/retired.yml").exists()
    state = load_project_state(project)
    assert state.lock["children"]["primary"]["repo"] == str(tmp_path / "replacement")
    assert state.lock["children"]["secondary"]["requested_ref"] == "v1.0.0"
    assert state.manifest["compose"]["shared"]["strategy"] == "concat"
    assert [(row.path, row.sources) for row in state.files] == [
        ("parent.txt", ()),
        ("shared", ("secondary", "primary")),
    ]


def test_complete_candidate_reconciles_files_without_copier_update_or_tasks(
    tmp_path, monkeypatch
):
    marker = tmp_path / "task-ran"
    tasks = [
        [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).touch()",
        ]
    ]
    child = create_copier_template(
        tmp_path / "child",
        {"_skip_if_exists": ["replace", "adopt"], "_tasks": tasks},
        {"replace": "old", "adopt": "old", "keep": "base", "retired": "delete"},
    )
    parent = make_parent(
        tmp_path / "parent",
        manifest={"dependencies": [{"name": "tool", "repo": "../child"}]},
    )
    project = create_project(parent, monkeypatch)
    (project / "adopt").write_text("new")
    (project / "keep").write_text("local")
    (project / "identical").write_text("new unmanaged")
    (project / "identical").chmod(0o644)
    (project / "unmanaged").write_text("not in the candidate")
    adopted_inode = (project / "adopt").stat().st_ino
    identical_inode = (project / "identical").stat().st_ino
    git(child, "rm", "retired")
    commit_files(
        child,
        {"replace": "new", "adopt": "new", "identical": "new unmanaged"},
        "Refresh child files",
    )
    commit_files(
        parent,
        {
            "copier.yaml": yaml.safe_dump(
                {"_subdirectory": "template", "_tasks": tasks}
            ),
            "template/{{ _folder_name }}.txt.jinja": "{{ _folder_name }}",
        },
        "Add a project-named file and parent task",
    )
    monkeypatch.setattr(Worker, "run_update", fail_if_called)

    assert main(["update"]) == 0
    assert (project / "replace").read_text() == "new"
    assert (project / "adopt").stat().st_ino == adopted_inode
    assert (project / "identical").stat().st_ino == identical_inode
    assert (project / "keep").read_text() == "local"
    assert (project / "unmanaged").read_text() == "not in the candidate"
    assert (project / "my-project.txt").read_text() == "my-project"
    assert not (project / "retired").exists() and not marker.exists()
    state = {row.path: row.sha256 for row in load_project_state(project).files}
    assert state == {
        path: hashlib.sha256(value).hexdigest()
        for path, value in {
            "adopt": b"new",
            "identical": b"new unmanaged",
            "keep": b"base",
            "my-project.txt": b"my-project",
            "parent.txt": b"parent",
            "replace": b"new",
        }.items()
    }


def test_conflicts_prevent_any_file_or_state_change(tmp_path, monkeypatch, capsys):
    parent = make_parent(
        tmp_path / "parent", files={"three": "base", "retired": "base", "safe": "base"}
    )
    project = create_project(parent, monkeypatch)
    (project / "three").write_text("PRIVATE_CURRENT_CONTENT")
    (project / "retired").write_text("local edit")
    (project / "unmanaged").write_text("same bytes, incompatible mode")
    (project / "unmanaged").chmod(0o755)
    git(parent, "rm", "template/retired")
    commit_files(
        parent,
        {
            "template/three": "PRIVATE_CANDIDATE_CONTENT",
            "template/unmanaged": "same bytes, incompatible mode",
            "template/safe": "new",
        },
        "Introduce three conflicts and an independent update",
    )
    before = snapshot(project)
    capsys.readouterr()

    assert main(["update", "--vcs-ref", "main"]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafUpdateConflictError:")
    assert all(name in error for name in ("three", "retired", "unmanaged"))
    assert "PRIVATE_" not in error
    assert snapshot(project) == before
    assert not (project / ".scaf/transactions").exists()


@pytest.mark.parametrize(
    ("name", "payload", "diagnostic"),
    [
        ("manifest.yml", None, "FileNotFoundError"),
        ("lock.yml", "schema_version: 99 # PRIVATE_INPUT\n", "ScafValidationError"),
        (
            "answers/parent.yml",
            "token: @PRIVATE_INPUT\n",
            "invalid YAML (ScannerError)",
        ),
        (
            "answers/parent.yml",
            "token: !!bool PRIVATE_INPUT\n",
            "invalid YAML (KeyError)",
        ),
        (
            "answers/parent.yml",
            "token: &a [PRIVATE_INPUT, *a]\n",
            "parent.yml: invalid project state: Recursive YAML alias",
        ),
        (
            "answers/parent.yml",
            "token: PRIVATE_INPUT\ntoken: other\n",
            "parent.yml:2:1: invalid project state: Duplicate YAML key",
        ),
        (
            "state.json",
            '{"schema_version":1,"files":[{"path":"PRIVATE_INPUT","owner":7}]}',
            "ScafValidationError",
        ),
        ("state.json", '{"PRIVATE_INPUT":}', "JSONDecodeError"),
    ],
)
def test_invalid_state_errors_are_redacted_and_precede_resolution(
    tmp_path, monkeypatch, capsys, name, payload, diagnostic
):
    parent = make_parent(tmp_path / "parent", files={"file": "untouched"})
    project = create_project(parent, monkeypatch)
    path = project / ".scaf" / name
    if payload is None:
        path.unlink()
    else:
        path.write_text(payload)
    before = snapshot(project)
    monkeypatch.setattr(GitClient, "clone", fail_if_called)

    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafValidationError:") and str(path) in error
    assert diagnostic in error and "PRIVATE_INPUT" not in error
    assert "_RecursiveYamlAlias" not in error and "_DuplicateYamlKey" not in error
    assert snapshot(project) == before
    assert not (project / ".scaf/transactions").exists()


@pytest.mark.parametrize("source", ["parent", "child"])
@pytest.mark.parametrize(
    ("invalid_tag", "can_create_tag"),
    [
        ("PRIVATE_NOT_A_RELEASE", True),
        ("v3.0.0rc1", True),
        ("v1.0+private.lock", False),
        (" v1.0+private ", False),
    ],
)
def test_invalid_omitted_lock_tag_is_rejected_before_resolution(
    tmp_path, monkeypatch, capsys, source, invalid_tag, can_create_tag
):
    child = create_copier_template(tmp_path / "child", {}, {"child.txt": "child"})
    parent = make_parent(
        tmp_path / "parent",
        manifest={"dependencies": [{"name": "tool", "repo": "../child"}]},
    )
    if can_create_tag:
        repo = parent if source == "parent" else child
        create_tag(repo, invalid_tag, git(repo, "rev-parse", "HEAD"))
    project = create_project(parent, monkeypatch)
    lock_path = project / ".scaf/lock.yml"
    lock = yaml.safe_load(lock_path.read_text())
    record = lock["parent"] if source == "parent" else lock["children"]["tool"]
    assert record["selected_ref"] == "HEAD"
    record["selected_ref"] = invalid_tag
    lock_path.write_text(yaml.safe_dump(lock))
    before = snapshot(project)
    monkeypatch.setattr(GitClient, "_run", fail_if_called)

    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ScafValidationError:") and str(lock_path) in error
    assert invalid_tag.strip() not in error
    assert snapshot(project) == before


@pytest.mark.parametrize("source", ["parent", "child"])
def test_mismatched_state_requests_are_rejected_before_resolution(
    tmp_path, monkeypatch, capsys, source
):
    create_copier_template(tmp_path / "child", {}, {"child": "untouched"})
    parent = make_parent(
        tmp_path / "parent",
        manifest={"dependencies": [{"name": "tool", "repo": "../child"}]},
    )
    project = create_project(parent, monkeypatch)
    path = project / ".scaf/manifest.yml"
    manifest = yaml.safe_load(path.read_text())
    if source == "parent":
        manifest["parent"]["requested_ref"] = "PRIVATE_INPUT"
    else:
        manifest["dependencies"][0]["ref"] = "PRIVATE_INPUT"
    path.write_text(yaml.safe_dump(manifest))
    before = snapshot(project)
    monkeypatch.setattr(GitClient, "clone", fail_if_called)

    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert (
        "ScafValidationError:" in error
        and "lock.yml" in error
        and "manifest.yml" in error
    )
    assert "PRIVATE_INPUT" not in error
    assert snapshot(project) == before


@pytest.mark.parametrize("command", ["status", "update"])
def test_missing_metadata_is_rejected(command, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(GitClient, "clone", fail_if_called)
    monkeypatch.setattr("scaf_cli.project_lock.fcntl.flock", fail_if_called)
    assert main([command]) == 2
    assert capsys.readouterr().err == (
        "ScafValidationError: This command must run from a Compose project root.\n"
    )
    assert not (tmp_path / ".scaf").exists()


@pytest.mark.parametrize("args", [["update", "--child", "tool"], ["eject"]])
def test_unsupported_commands_are_argparse_usage_errors(args, capsys):
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
    assert "usage:" in capsys.readouterr().err
