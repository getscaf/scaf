import json
import os
import unicodedata

import pytest
from support.git_repositories import commit_files
from support.transaction_projects import snapshot
from support.update_projects import create_project, make_parent

from scaf_cli import transactions
from scaf_cli.cli import main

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


def test_drop_missing_managed_file_next_to_unmanaged_directory(tmp_path, monkeypatch):
    path = "docs/a.txt"
    parent = make_parent(tmp_path / "parent", files={path: "managed"})
    project = create_project(parent, monkeypatch)
    (project / path).unlink()
    neighbor = project / "Docs"
    try:
        neighbor.mkdir()
    except FileExistsError:
        pytest.skip("requires a filesystem that stores both spellings separately")
    local = neighbor / "a.txt"
    local.write_text("unmanaged")
    original_stat = local.stat()

    (parent / "template" / path).unlink()
    commit_files(parent, {}, "Remove managed file")

    assert main(["update"]) == 0
    state = json.loads((project / ".scaf/state.json").read_text())
    assert path not in {entry["path"] for entry in state["files"]}
    assert list((project / "docs").iterdir()) == []
    assert list(neighbor.iterdir()) == [local]
    assert local.read_text() == "unmanaged"
    assert os.path.samestat(local.stat(), original_stat)
    assert local.stat().st_mtime_ns == original_stat.st_mtime_ns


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
