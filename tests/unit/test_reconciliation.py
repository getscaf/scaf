import hashlib
import os
import socket
import stat
from dataclasses import replace
from typing import cast

import pytest

from scaf_cli.candidate import ComposeCandidate, CompositionAnalysis
from scaf_cli.errors import ScafUpdateConflictError
from scaf_cli.inventory import FileRecord
from scaf_cli.reconciliation import (
    DeleteOperation,
    FileSnapshot,
    KeepOperation,
    StateOnlyOperation,
    WriteOperation,
    plan_reconciliation,
)
from scaf_cli.state_files import ManagedFileState, ProjectState


def _entry(
    path, content=b"old", mode=0o644, *, owner="parent", sources=(), kind="text"
):
    return ManagedFileState(
        path,
        owner,
        sources,
        hashlib.sha256(content).hexdigest(),
        mode,
        bool(mode & 0o111),
        kind,
    )


def _previous(*files):
    return ProjectState(
        {"parent": {"requested_ref": "old"}},
        {"parent": {"commit": "a" * 40}},
        {"parent": {"name": "old project"}},
        files,
    )


def _candidate(*rows):
    files = {
        entry.path: FileRecord(entry.path, content, entry.mode, entry.kind)
        for entry, content in rows
    }
    state = ProjectState(
        {"parent": {"requested_ref": "new"}},
        {"parent": {"commit": "b" * 40}},
        {"parent": {"name": "private candidate answer"}},
        tuple(entry for entry, _ in rows),
    )
    # Analysis is only needed by the renderer; this tests the assembled input.
    return ComposeCandidate(cast(CompositionAnalysis, None), files, state)


def _put(root, path, content, mode=0o644):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    target.chmod(mode)
    return target


@pytest.mark.parametrize("new, mode", [(b"new\x00\xff\r\n", 0o644), (b"old", 0o755)])
def test_writes_candidate_when_current_matches_previous(tmp_path, new, mode):
    target = _put(tmp_path, "nested/file", b"old")
    candidate = _candidate((_entry("nested/file", new, mode), new))

    plan = plan_reconciliation(_previous(_entry("nested/file")), tmp_path, candidate)

    assert plan.operations == (WriteOperation("nested/file", FileSnapshot(new, mode)),)
    assert plan.result_state == candidate.state
    assert target.read_bytes() == b"old"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


@pytest.mark.parametrize("current, mode", [(b"new", 0o644), (b"old", 0o755)])
def test_state_only_when_current_matches_changed_candidate(tmp_path, current, mode):
    target = _put(tmp_path, "file", current, mode)
    entry = _entry("file", current, mode)
    candidate = _candidate((entry, current))

    plan = plan_reconciliation(_previous(_entry("file")), tmp_path, candidate)

    assert plan.operations == (StateOnlyOperation("file", entry),)
    assert plan.result_state == candidate.state
    assert target.read_bytes() == current
    assert stat.S_IMODE(target.stat().st_mode) == mode


@pytest.mark.parametrize("current, mode", [(b"edited", 0o751), (b"old", 0o644)])
def test_keeps_local_edits_with_previous_facts_and_new_owner(tmp_path, current, mode):
    target = _put(tmp_path, "file", current, mode)
    previous = _entry("file", mode=0o751, kind="binary")
    incoming = _entry("file", mode=0o751, owner="prefer", sources=("tools",))
    candidate = _candidate((incoming, b"old"))

    plan = plan_reconciliation(_previous(previous), tmp_path, candidate)

    expected = replace(previous, owner="prefer", sources=("tools",))
    assert plan.operations == (KeepOperation("file", expected),)
    assert plan.result_state == replace(candidate.state, files=(expected,))
    assert target.read_bytes() == current
    assert stat.S_IMODE(target.stat().st_mode) == mode


def test_mixed_plan_uses_candidate_metadata_and_sorted_operations(tmp_path):
    unchanged = _put(tmp_path, "a-delete", b"old")
    adopted = _put(tmp_path, "z-adopt", b"present", 0o750)
    metadata = _put(tmp_path, ".scaf/state.json", b"prior state")
    git = _put(tmp_path, ".git/config", b"not managed")
    previous = _previous(_entry("a-delete"), _entry(".scaf/state.json"))
    new = _entry("b/new", b"new")
    identical = _entry("z-adopt", b"present", 0o750)
    candidate = _candidate((identical, b"present"), (new, b"new"))

    plan = plan_reconciliation(previous, tmp_path, candidate)

    assert plan.operations == (
        DeleteOperation("a-delete"),
        WriteOperation("b/new", FileSnapshot(b"new", 0o644)),
        StateOnlyOperation("z-adopt", identical),
    )
    assert plan.result_state == replace(candidate.state, files=(new, identical))
    assert unchanged.read_bytes() == b"old"
    assert adopted.read_bytes() == b"present"
    assert metadata.read_bytes() == b"prior state"
    assert git.read_bytes() == b"not managed"
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        ".git",
        ".scaf",
        "a-delete",
        "z-adopt",
    ]


@pytest.mark.parametrize(
    "local, local_mode, incoming, incoming_mode",
    [
        (b"private local data", 0o644, b"private candidate data", 0o644),
        (b"old", 0o600, b"old", 0o755),
    ],
)
def test_aggregates_conflicts_without_mutation_or_sensitive_data(
    tmp_path, local, local_mode, incoming, incoming_mode
):
    contents = {
        "a-write": (b"old", 0o644),
        "b-delete": (b"old", 0o644),
        "c-remove-edits": (b"old", 0o755),
        "m-overlap-bytes": (b"private unmanaged data", 0o644),
        "n-overlap-mode": (b"same", 0o600),
        "z-diverged": (local, local_mode),
    }
    for path, (content, mode) in contents.items():
        _put(tmp_path, path, content, mode)
    previous = _previous(
        *map(_entry, ("z-diverged", "c-remove-edits", "b-delete", "a-write"))
    )
    candidate = _candidate(
        (_entry("z-diverged", incoming, incoming_mode), incoming),
        (_entry("n-overlap-mode", b"same"), b"same"),
        (_entry("m-overlap-bytes", b"incoming"), b"incoming"),
        (_entry("a-write", b"new"), b"new"),
    )

    with pytest.raises(ScafUpdateConflictError) as error:
        plan_reconciliation(previous, tmp_path, candidate)

    message = str(error.value)
    reasons = {
        "c-remove-edits": "delet",
        "m-overlap-bytes": "unmanaged",
        "n-overlap-mode": "unmanaged",
        "z-diverged": "changed",
    }
    lines = message.splitlines()
    assert [
        next(path for path in reasons if path in line)
        for line in lines
        if any(path in line for path in reasons)
    ] == list(reasons)
    for path, reason in reasons.items():
        assert any(path in line and reason in line.lower() for line in lines)
    assert "private" not in message
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(contents)
    for path, (content, mode) in contents.items():
        assert (tmp_path / path).read_bytes() == content
        assert stat.S_IMODE((tmp_path / path).stat().st_mode) == mode


def test_local_deletion_is_preserved_when_candidate_is_unchanged(tmp_path):
    previous = _entry("dir/file")
    incoming = replace(previous, owner="prefer", sources=("tools",))
    candidate = _candidate((incoming, b"old"))

    plan = plan_reconciliation(_previous(previous), tmp_path, candidate)

    assert plan.operations == (KeepOperation("dir/file", incoming),)
    assert plan.result_state == candidate.state
    assert not list(tmp_path.iterdir())


def test_local_deletion_conflicts_when_candidate_changed(tmp_path):
    candidate = _candidate((_entry("file", b"new"), b"new"))

    with pytest.raises(
        ScafUpdateConflictError, match="deleted locally, changed in template"
    ):
        plan_reconciliation(_previous(_entry("file")), tmp_path, candidate)


def test_file_deleted_locally_and_in_candidate_is_removed_from_state(tmp_path):
    candidate = _candidate()
    plan = plan_reconciliation(_previous(_entry("file")), tmp_path, candidate)
    assert plan.operations == ()
    assert plan.result_state == candidate.state


@pytest.mark.parametrize("path", [".scaf/state.json", ".git/config", ".GIT"])
def test_candidate_cannot_manage_reserved_paths(tmp_path, path):
    candidate = _candidate((_entry(path), b"old"))
    with pytest.raises(ScafUpdateConflictError, match="reserved") as error:
        plan_reconciliation(_previous(), tmp_path, candidate)
    assert path in str(error.value)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("ancestor", [False, True], ids=["leaf", "ancestor"])
def test_symlinks_are_not_followed_even_to_identical_unmanaged_files(
    tmp_path, ancestor
):
    root = tmp_path / "project"
    root.mkdir()
    sentinel = _put(tmp_path, "outside/file", b"old")
    if ancestor:
        (root / "link").symlink_to(sentinel.parent, target_is_directory=True)
        path = "link/file"
    else:
        (root / "link").symlink_to(sentinel)
        path = "link"
    with pytest.raises(ScafUpdateConflictError, match="symlink"):
        plan_reconciliation(_previous(), root, _candidate((_entry(path), b"old")))
    assert (root / "link").is_symlink()
    assert sentinel.read_bytes() == b"old"


def test_fifo_and_socket_are_not_opened_as_files(tmp_path):
    os.mkfifo(tmp_path / "fifo")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(tmp_path / "socket"))
        candidate = _candidate((_entry("fifo"), b"old"), (_entry("socket"), b"old"))
        with pytest.raises(ScafUpdateConflictError) as error:
            plan_reconciliation(_previous(), tmp_path, candidate)
    assert "fifo" in str(error.value)
    assert "socket" in str(error.value)


def test_device_is_rejected_before_open(tmp_path, monkeypatch):
    target = tmp_path / "device"
    target.touch()
    # Represent a device only at the stat boundary: mknod needs privileges.
    real_lstat = os.lstat
    real_open = os.open

    def lstat_device(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if path == target.name or path == target:
            return os.stat_result((stat.S_IFCHR | 0o600, *tuple(info)[1:]))
        return info

    def never_open_device(path, *args, **kwargs):
        assert path not in (target, target.name)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat_device)
    monkeypatch.setattr(os, "open", never_open_device)
    with pytest.raises(ScafUpdateConflictError, match="device"):
        plan_reconciliation(
            _previous(), tmp_path, _candidate((_entry("device"), b"old"))
        )


@pytest.mark.parametrize(
    "path, reason", [("file/child", "ancestor"), ("directory", "directory")]
)
def test_current_tree_blocks_file_directory_changes(tmp_path, path, reason):
    _put(tmp_path, "file", b"old")
    _put(tmp_path, "directory/child", b"old")

    with pytest.raises(ScafUpdateConflictError, match=reason) as error:
        plan_reconciliation(_previous(), tmp_path, _candidate((_entry(path), b"old")))
    assert path in str(error.value)


@pytest.mark.parametrize("old, new", [("path", "path/child"), ("path/child", "path")])
def test_managed_file_directory_transitions_conflict_even_if_current_is_missing(
    tmp_path, old, new
):
    with pytest.raises(ScafUpdateConflictError) as error:
        plan_reconciliation(
            _previous(_entry(old)), tmp_path, _candidate((_entry(new), b"old"))
        )
    lines = str(error.value).splitlines()
    for path in (old, new):
        assert any(
            line.startswith(f"{path!r}:") and "directory" in line for line in lines
        )


def test_case_only_rename_conflicts_without_a_current_file(tmp_path):
    previous = _previous(_entry("Readme"))
    candidate = _candidate((_entry("README"), b"old"))

    with pytest.raises(ScafUpdateConflictError) as error:
        plan_reconciliation(previous, tmp_path, candidate)

    lines = str(error.value).splitlines()[1:]
    assert [line.split(":", 1)[0] for line in lines] == ["'README'", "'Readme'"]
    assert all("case-only rename from 'Readme' to 'README'" in line for line in lines)


@pytest.mark.parametrize(
    "existing, incoming, collision",
    [("App/other", "app/new", "App"), ("app/PATH", "app/path", "PATH")],
)
def test_new_path_conflicts_with_case_variant_components(
    tmp_path, existing, incoming, collision
):
    target = _put(tmp_path, existing, b"old")
    candidate = _candidate((_entry(incoming), b"old"))

    with pytest.raises(ScafUpdateConflictError) as error:
        plan_reconciliation(_previous(), tmp_path, candidate)

    assert f"{incoming!r}:" in str(error.value)
    assert f"collides with existing {collision!r}" in str(error.value)
    assert target.read_bytes() == b"old"


def test_new_path_conflicts_with_case_variant_even_when_exact_name_exists(tmp_path):
    target = _put(tmp_path, "Output", b"old")
    exact = tmp_path / "output"
    if exact.exists():
        pytest.skip("filesystem does not support case-distinct siblings")
    _put(tmp_path, exact.name, b"old")
    candidate = _candidate((_entry(exact.name), b"old"))

    with pytest.raises(
        ScafUpdateConflictError, match="collides with existing 'Output'"
    ):
        plan_reconciliation(_previous(), tmp_path, candidate)

    assert target.read_bytes() == exact.read_bytes() == b"old"


@pytest.mark.parametrize("component", ["dir", "file"])
def test_replacement_between_stat_and_open_is_rejected(
    tmp_path, monkeypatch, component
):
    target = _put(tmp_path, "dir/file", b"old")
    replacement = _put(tmp_path, "replacement/file", b"old")
    real_open = os.open

    def replace_on_open(path, *args, **kwargs):
        if path == component and kwargs.get("dir_fd") is not None:
            if component == "dir":
                target.parent.rename(tmp_path / "original")
                replacement.parent.rename(target.parent)
            else:
                replacement.replace(target)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace_on_open)
    with pytest.raises(ScafUpdateConflictError, match="dir/file"):
        plan_reconciliation(
            _previous(), tmp_path, _candidate((_entry("dir/file"), b"old"))
        )
    assert target.read_bytes() == b"old"


@pytest.mark.parametrize("previous_path", [".git/config", ".GIT"])
def test_previously_managed_git_path_conflicts_without_reading_it(
    tmp_path, previous_path
):
    with pytest.raises(
        ScafUpdateConflictError,
        match=r"previously managed path under \.git is not supported",
    ) as error:
        plan_reconciliation(_previous(_entry(previous_path)), tmp_path, _candidate())

    assert f"{previous_path!r}:" in str(error.value)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "collisions", [("tree/App/one", "tree/app/two", "tree/App/three"), ("File", "file")]
)
def test_candidate_cannot_create_case_collisions_in_an_empty_tree(tmp_path, collisions):
    candidate = _candidate(
        *((_entry(path), b"old") for path in (*collisions, "unrelated"))
    )
    with pytest.raises(ScafUpdateConflictError) as error:
        plan_reconciliation(_previous(), tmp_path, candidate)

    lines = str(error.value).splitlines()[1:]
    assert [line.split(":", 1)[0] for line in lines] == [
        repr(path) for path in sorted(collisions)
    ]
    assert all("case" in line for line in lines)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("alias", ["Dir", "dir/FILE"])
def test_case_alias_appearing_after_first_listing_conflicts(
    tmp_path, monkeypatch, alias
):
    if alias.startswith("dir/"):
        (tmp_path / "dir").mkdir()
    real_listdir = os.listdir
    alias_parent = (tmp_path / alias).parent.stat()

    def listdir_then_create_alias(fd):
        entries = real_listdir(fd)
        if (
            os.path.samestat(os.fstat(fd), alias_parent)
            and not (tmp_path / alias).exists()
        ):
            _put(tmp_path, alias + "/sentinel" if alias == "Dir" else alias, b"old")
        return entries

    monkeypatch.setattr(os, "listdir", listdir_then_create_alias)
    with pytest.raises(ScafUpdateConflictError, match="collides with existing"):
        plan_reconciliation(
            _previous(), tmp_path, _candidate((_entry("dir/file"), b"old"))
        )

    sentinel = alias + "/sentinel" if alias == "Dir" else alias
    assert (tmp_path / sentinel).read_bytes() == b"old"


@pytest.mark.parametrize("when", ["ancestor-lstat", "leaf-open"])
def test_retargeted_root_binding_conflicts(tmp_path, monkeypatch, when):
    parent = tmp_path / "ancestor"
    root = parent / "project"
    _put(root, "dir/file", b"original")
    outside = _put(tmp_path, "outside/project/dir/file", b"external")
    outside_directory = outside.parent.stat()
    real_lstat = os.lstat
    real_open = os.open
    moved = False
    opened_outside = False

    def retarget():
        nonlocal moved
        moved = True
        parent.rename(tmp_path / "original")
        parent.symlink_to(tmp_path / "outside", target_is_directory=True)

    def retarget_after_stat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if (
            when == "ancestor-lstat"
            and str(path) in ("dir", str(root / "dir"))
            and not moved
        ):
            retarget()
        return info

    def check_open(path, *args, **kwargs):
        nonlocal opened_outside
        if path == "file":
            opened_outside = os.path.samestat(
                os.fstat(kwargs["dir_fd"]), outside_directory
            )
            if when == "leaf-open" and not moved:
                retarget()
        return real_open(path, *args, **kwargs)

    real_path_lstat = type(root).lstat

    def retarget_after_path_lstat(path):
        info = real_path_lstat(path)
        if when == "ancestor-lstat" and path == root / "dir" and not moved:
            retarget()
        return info

    monkeypatch.setattr(type(root), "lstat", retarget_after_path_lstat)
    monkeypatch.setattr(os, "lstat", retarget_after_stat)
    monkeypatch.setattr(os, "open", check_open)
    incoming = b"external" if when == "ancestor-lstat" else b"original"
    with pytest.raises(ScafUpdateConflictError, match="dir/file"):
        plan_reconciliation(
            _previous(), root, _candidate((_entry("dir/file", incoming), incoming))
        )
    assert moved
    assert not opened_outside
    assert outside.read_bytes() == b"external"
