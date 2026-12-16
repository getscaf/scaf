import ctypes
import errno
import os
import stat
import sys
from types import SimpleNamespace

import pytest
from support.copier_templates import create_copier_template

from scaf_cli import atomic_fs, managed_paths, staging
from scaf_cli.cli import main
from scaf_cli.errors import ScafTemplateError, ScafTransactionError, ScafValidationError
from scaf_cli.inventory import FileRecord
from scaf_cli.manifest import parse_manifest
from scaf_cli.ownership import Owner
from scaf_cli.sources import ResolvedSource
from scaf_cli.state_files import build_project_state


def _render(root):
    source = ResolvedSource(
        str(root), str(root), root, None, "omitted", "HEAD", "a" * 40
    )
    files = {"bin/tool": FileRecord("bin/tool", b"\x00\xff\r\n", 0o100751, "binary")}
    state = build_project_state(
        parse_manifest("{}", "1.26.2"),
        source,
        {},
        {"parent": {}},
        {"bin/tool": Owner("parent", ("parent",))},
        files,
        classifications={},
    )
    staging.write_candidate(root, files, state)


def test_candidate_is_complete_in_a_sibling_before_one_rename(tmp_path, monkeypatch):
    destination = tmp_path / "project"
    renamed = []
    real_rename = staging.rename_directory_noreplace

    def render(root):
        assert root.parent == destination.parent.resolve()
        assert root.name.startswith(".project.scaf-")
        assert not destination.exists()
        _render(root)
        assert not destination.exists()

    def check_commit(source, target, **kwargs):
        assert not destination.exists()
        assert (source / ".scaf/state.json").is_file()
        assert (source / "bin/tool").is_file()
        real_rename(source, target, **kwargs)
        renamed.append(source)

    monkeypatch.setattr(staging, "rename_directory_noreplace", check_commit)
    staging.stage_create(destination, render)
    assert len(renamed) == 1
    assert not renamed[0].exists()
    assert (destination / "bin/tool").read_bytes() == b"\x00\xff\r\n"
    assert stat.S_IMODE((destination / "bin/tool").stat().st_mode) == 0o751
    assert not (destination / ".scaf/transactions").exists()
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("kind", ["directory", "file", "dangling symlink"])
def test_existing_destination_fails_before_render(tmp_path, kind):
    destination = tmp_path / "project"
    if kind == "directory":
        destination.mkdir()
    elif kind == "file":
        destination.touch()
    else:
        destination.symlink_to(tmp_path / "missing")

    def never_render(root):
        pytest.fail("Existing destination reached rendering")

    with pytest.raises(ScafValidationError, match="project"):
        staging.stage_create(destination, never_render)
    assert list(tmp_path.iterdir()) == [destination]


def test_create_does_not_follow_symlink_inserted_at_missing_parent(
    tmp_path, monkeypatch
):
    outside = tmp_path / "outside"
    outside.mkdir()
    missing = tmp_path / "missing"
    mkdir = os.mkdir

    def compete(path, *args, dir_fd=None, **kwargs):
        if path == missing.name and dir_fd is not None:
            missing.symlink_to(outside, target_is_directory=True)
        return mkdir(path, *args, dir_fd=dir_fd, **kwargs)

    def never_render(root):
        pytest.fail("Replacement symlink reached rendering")

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", compete)
        with pytest.raises(ScafValidationError, match="destination parent"):
            staging.stage_create(missing / "nested/project", never_render)
    assert missing.is_symlink()
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("replace", [False, True], ids=["owned", "replaced"])
def test_staging_open_failure_cleans_up_only_owned_entry(
    tmp_path, monkeypatch, replace
):
    destination = tmp_path / "project"
    original = tmp_path / "original"
    open_directory = os.open

    def fail_open(path, flags, *, dir_fd=None):
        if dir_fd is not None and str(path).startswith(".project.scaf-"):
            if replace:
                entry = tmp_path / path
                entry.rename(original)
                entry.mkdir()
                (entry / "keep").write_text("replacement")
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        return open_directory(path, flags, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", fail_open)
        with pytest.raises(ScafTransactionError, match=r"\.project\.scaf-"):
            staging.stage_create(destination, _render)
    assert not destination.exists()
    if replace:
        (leftover,) = tmp_path.glob(".project.scaf-*")
        assert (leftover / "keep").read_text() == "replacement"
    else:
        assert list(tmp_path.iterdir()) == []


def test_render_error_preserves_original_error_and_removes_staging(tmp_path):
    destination = tmp_path / "project"
    error = ScafTemplateError("render failed")

    def fail_render(root):
        (root / "partial").touch()
        raise error

    with pytest.raises(ScafTemplateError) as raised:
        staging.stage_create(destination, fail_render)
    assert raised.value is error
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can remove files from mode 0555")
def test_failed_parent_task_removes_read_only_staging_without_following_links(tmp_path):
    destination = tmp_path / "project"
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o555)
    error = ScafTemplateError("parent task failed")

    def fail_task(root):
        read_only = root / "read-only"
        read_only.mkdir()
        (read_only / "partial").touch()
        (read_only / "outside-link").symlink_to(outside, target_is_directory=True)
        read_only.chmod(0o555)
        raise error

    try:
        with pytest.raises(ScafTemplateError) as raised:
            staging.stage_create(destination, fail_task)
        assert raised.value is error
        assert stat.S_IMODE(outside.stat().st_mode) == 0o555
        assert list(tmp_path.iterdir()) == [outside]
    finally:
        for leftover in tmp_path.glob(".project.scaf-*/read-only"):
            leftover.chmod(0o755)


requires_mode_zero_repair = pytest.mark.skipif(
    sys.platform != "linux" or not hasattr(os, "O_PATH") or os.geteuid() == 0,
    reason="requires Linux O_PATH and a non-root user",
)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open mode-0 directories")
@pytest.mark.parametrize(
    "repair",
    [
        pytest.param(True, marks=requires_mode_zero_repair, id="linux-repair"),
        pytest.param(False, id="non-linux-fail-closed"),
    ],
)
def test_create_handles_mode_zero_directory_after_task_failure(
    tmp_path, isolate_git_config, monkeypatch, capsys, repair
):
    if not repair:
        monkeypatch.setattr(managed_paths, "sys", SimpleNamespace(platform="darwin"))
    source = create_copier_template(
        tmp_path / "parent",
        {
            "_subdirectory": "template",
            "_tasks": [
                [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; p = Path('blocked'); p.mkdir(); "
                    "(p / 'task-output').touch(); p.chmod(0); raise SystemExit(4)",
                ]
            ],
        },
        {"scaf.yaml": "{}\n"},
    )
    destination = tmp_path / "project"
    try:
        assert main(["create", str(source), str(destination), "--defaults"]) == 2
        error, *notes = capsys.readouterr().err.splitlines()
        assert error.startswith("ScafTemplateError: Parent task 1 ")
        assert error.endswith("failed: exit status 4.")
        assert not destination.exists()
        leftovers = list(tmp_path.resolve().glob(".project.scaf-*"))
        if repair:
            assert not leftovers
            assert not notes
        else:
            (leftover,) = leftovers
            assert stat.S_IMODE((leftover / "blocked").stat().st_mode) == 0
            (note,) = notes
            assert note.startswith(f"Cannot remove staging directory '{leftover}': ")
    finally:
        for leftover in tmp_path.glob(".project.scaf-*/blocked"):
            leftover.chmod(0o700)


@requires_mode_zero_repair
def test_cleanup_does_not_chmod_a_replacement_for_a_mode_zero_child(
    tmp_path, monkeypatch
):
    destination = tmp_path / "project"
    open_directory = os.open
    stage = None

    def replace_before_pin(name, flags, *, dir_fd=None):
        if name == "blocked" and flags & os.O_PATH:
            blocked = stage / name
            blocked.rename(stage / "original")
            blocked.mkdir()
            (blocked / "keep").write_text("replacement")
            blocked.chmod(0)
        return open_directory(name, flags, dir_fd=dir_fd)

    def fail_task(root):
        nonlocal stage
        stage = root
        (stage / "blocked").mkdir(mode=0)
        raise ScafTemplateError("parent task failed")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", replace_before_pin)
            with pytest.raises(ScafTemplateError, match="parent task failed"):
                staging.stage_create(destination, fail_task)
        assert (stage / "original").exists()
        blocked = stage / "blocked"
        assert stat.S_IMODE(blocked.stat().st_mode) == 0
        blocked.chmod(0o700)
        assert (blocked / "keep").read_text() == "replacement"
    finally:
        if stage is not None:
            for name in ("original", "blocked"):
                if (stage / name).exists():
                    (stage / name).chmod(0o700)


def test_create_reports_staging_path_when_cleanup_fails(
    tmp_path, isolate_git_config, monkeypatch, capsys
):
    source = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template", "_tasks": [[sys.executable, "-c", "exit(4)"]]},
        {"scaf.yaml": "{}\n"},
    )
    destination = tmp_path / "project"

    def fail_cleanup(*args):
        raise OSError(errno.EIO, "forced cleanup failure", "rendered-secret")

    monkeypatch.setattr(managed_paths, "remove_verified_directory", fail_cleanup)
    assert main(["create", str(source), str(destination), "--defaults"]) == 2
    error, *notes = capsys.readouterr().err.splitlines()
    assert error.startswith("ScafTemplateError: Parent task 1 ")
    assert error.endswith("failed: exit status 4.")
    (leftover,) = tmp_path.resolve().glob(".project.scaf-*")
    assert len(notes) == 1
    assert notes[0].startswith(f"Cannot remove staging directory '{leftover}': ")
    assert "forced cleanup failure" in notes[0]
    assert "rendered-secret" not in notes[0]
    assert not destination.exists()


def test_unremovable_staging_reports_leftover_without_masking_render_error(tmp_path):
    destination = tmp_path / "project"
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o555)
    error = ScafTemplateError("parent task failed")

    def fail_task(root):
        root.rmdir()
        root.symlink_to(outside, target_is_directory=True)
        raise error

    with pytest.raises(ScafTemplateError) as raised:
        staging.stage_create(destination, fail_task)
    assert raised.value is error
    (leftover,) = tmp_path.glob(".project.scaf-*")
    assert leftover.is_symlink()
    assert any(
        str(tmp_path.resolve() / leftover.name) in msg for msg in error.__notes__
    )
    assert stat.S_IMODE(outside.stat().st_mode) == 0o555
    assert not destination.exists()


def test_cleanup_leaves_replacement_staging_directory_untouched(tmp_path):
    tmp_path = tmp_path.resolve()
    destination = tmp_path / "project"
    original = tmp_path / "original"
    impostor = tmp_path / "impostor"
    impostor.mkdir()
    (impostor / "keep").write_bytes(b"not staged")
    impostor.chmod(0o555)
    error = ScafTemplateError("parent task failed")

    def fail_task(root):
        root.rename(original)
        impostor.rename(root)
        raise error

    try:
        with pytest.raises(ScafTemplateError) as raised:
            staging.stage_create(destination, fail_task)
        assert raised.value is error
        leftovers = list(tmp_path.glob(".project.scaf-*"))
        assert len(leftovers) == 1, "Cleanup removed the replacement directory"
        (leftover,) = leftovers
        assert stat.S_IMODE(leftover.stat().st_mode) == 0o555
        assert (leftover / "keep").read_bytes() == b"not staged"
        assert any(str(leftover) in message for message in error.__notes__)
        assert not destination.exists()
    finally:
        for leftover in tmp_path.glob(".project.scaf-*"):
            leftover.chmod(0o755)
        if impostor.exists():
            impostor.chmod(0o755)


def test_cleanup_stays_under_resolved_parent_when_alias_is_retargeted(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(parent, target_is_directory=True)
    error = ScafTemplateError("parent task failed")

    def fail_task(root):
        assert root.parent == parent.resolve()
        (root / "partial").touch()
        replacement = other / root.name
        replacement.mkdir()
        (replacement / "keep").write_bytes(b"not staged")
        alias.unlink()
        alias.symlink_to(other, target_is_directory=True)
        raise error

    with pytest.raises(ScafTemplateError) as raised:
        staging.stage_create(alias / "project", fail_task)
    assert raised.value is error
    replacements = list(other.iterdir())
    assert len(replacements) == 1, "Cleanup followed the retargeted alias"
    (replacement,) = replacements
    assert (replacement / "keep").read_bytes() == b"not staged"
    assert list(parent.iterdir()) == []


def test_commit_stays_under_resolved_parent_when_alias_is_retargeted(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(parent, target_is_directory=True)

    def render(root):
        _render(root)
        alias.unlink()
        alias.symlink_to(other, target_is_directory=True)

    staging.stage_create(alias / "project", render)
    assert list(other.iterdir()) == [], "Commit followed the retargeted alias"
    assert list(parent.iterdir()) == [parent / "project"]
    assert (parent / "project/bin/tool").read_bytes() == b"\x00\xff\r\n"


@pytest.mark.parametrize(
    "move_before_write", [True, False], ids=["before-write", "after-write"]
)
def test_create_rejects_replaced_resolved_parent(tmp_path, move_before_write):
    parent = tmp_path.resolve() / "parent"
    parent.mkdir()
    moved = tmp_path / "moved"
    destination = parent / "project"
    keep = parent / "keep"
    staging_root = None

    def render(root):
        nonlocal staging_root
        staging_root = root
        if not move_before_write:
            _render(root)
        parent.rename(moved)
        parent.mkdir()
        keep.write_bytes(b"not staged")
        if move_before_write:
            _render(root)

    with pytest.raises(ScafTransactionError) as raised:
        staging.stage_create(destination, render)
    assert staging_root is not None
    assert str(staging_root) in str(raised.value)
    assert str(destination) in str(raised.value)
    assert list(moved.iterdir()) == []
    assert keep.read_bytes() == b"not staged"
    if move_before_write:
        assert set(parent.iterdir()) == {keep, staging_root}
        assert (staging_root / "bin/tool").read_bytes() == b"\x00\xff\r\n"
        assert (staging_root / ".scaf/state.json").is_file()
    else:
        assert list(parent.iterdir()) == [keep]


@pytest.mark.skipif(
    sys.platform != "linux" or not hasattr(os, "O_PATH"), reason="requires Linux O_PATH"
)
@pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode 0300 directories")
def test_create_in_write_search_only_parent(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    destination = parent / "project"
    parent.chmod(0o300)
    try:
        staging.stage_create(destination, _render)
    finally:
        parent.chmod(0o700)
    assert list(parent.iterdir()) == [destination]
    assert (destination / "bin/tool").read_bytes() == b"\x00\xff\r\n"


def test_state_error_removes_staging(tmp_path):
    destination = tmp_path / "project"

    def fail_state(root):
        # Force the state writer to fail once the managed file is materialized.
        (root / ".scaf").touch()
        _render(root)

    with pytest.raises(FileExistsError, match=r"\.scaf"):
        staging.stage_create(destination, fail_state)
    assert list(tmp_path.iterdir()) == []


def test_commit_rechecks_destination_after_candidate_is_complete(tmp_path, monkeypatch):
    destination = tmp_path / "project"

    def render(root):
        _render(root)
        destination.mkdir()

    def never_rename(*args, **kwargs):
        pytest.fail("Destination should be rechecked after staging")

    monkeypatch.setattr(staging, "rename_directory_noreplace", never_rename)
    with pytest.raises(ScafTransactionError, match="project"):
        staging.stage_create(destination, render)
    assert list(tmp_path.iterdir()) == [destination]
    assert list(destination.iterdir()) == []


def test_atomic_rename_does_not_replace_empty_directory_created_after_recheck(
    tmp_path, monkeypatch
):
    destination = tmp_path / "project"
    real_rename = staging.rename_directory_noreplace

    def create_competing_directory(source, target, **kwargs):
        target.mkdir()
        real_rename(source, target, **kwargs)

    monkeypatch.setattr(
        staging, "rename_directory_noreplace", create_competing_directory
    )
    with pytest.raises(ScafTransactionError, match="already exists"):
        staging.stage_create(destination, _render)
    assert list(tmp_path.iterdir()) == [destination]
    assert list(destination.iterdir()) == []


@pytest.mark.parametrize(
    "code", [errno.EACCES, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP]
)
def test_linux_rename_error_removes_candidate_without_fallback(
    tmp_path, monkeypatch, code
):
    destination = tmp_path / "project"
    staging_prefix = str(tmp_path.resolve() / ".project.scaf-")

    def renameat2(source_fd, source, destination_fd, target, flags):
        assert source_fd == destination_fd
        assert os.path.samestat(os.fstat(source_fd), tmp_path.stat())
        assert flags == 1
        assert os.fsdecode(source).startswith(".project.scaf-")
        assert target == b"project"
        ctypes.set_errno(code)
        return -1

    monkeypatch.setattr(
        atomic_fs, "sys", SimpleNamespace(platform="linux", executable=sys.executable)
    )
    monkeypatch.setattr(
        atomic_fs.ctypes,
        "CDLL",
        lambda *args, **kwargs: SimpleNamespace(renameat2=renameat2),
    )
    with pytest.raises(ScafTransactionError) as raised:
        staging.stage_create(destination, _render)
    if code == errno.EACCES:
        assert staging_prefix in str(raised.value)
        assert str(destination) in str(raised.value)
        assert os.strerror(code) in str(raised.value)
    else:
        assert str(raised.value) == (
            f"Destination filesystem does not support exclusive directory rename for '{destination}'. "
            "Select a local filesystem that supports no-replace rename."
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("code", [0, errno.EEXIST, errno.ENOTSUP])
def test_macos_dispatch_passes_exclusive_flag_and_translates_errno(
    tmp_path, monkeypatch, code
):
    source = tmp_path / "stage"
    destination = tmp_path / "project"
    source.mkdir()

    def renamex_np(src, dst, flags):
        assert (src, dst, flags) == (os.fsencode(source), os.fsencode(destination), 4)
        if code:
            ctypes.set_errno(code)
            return -1
        os.rename(src, dst)
        return 0

    monkeypatch.setattr(
        atomic_fs, "sys", SimpleNamespace(platform="darwin", executable=sys.executable)
    )
    monkeypatch.setattr(
        atomic_fs.ctypes,
        "CDLL",
        lambda *args, **kwargs: SimpleNamespace(renamex_np=renamex_np),
    )
    if not code:
        atomic_fs.rename_directory_noreplace(source, destination)
        assert not source.exists()
        assert destination.is_dir()
    else:
        message = "already exists" if code == errno.EEXIST else "local filesystem"
        with pytest.raises(ScafTransactionError, match=message):
            atomic_fs.rename_directory_noreplace(source, destination)
        assert source.is_dir()
        assert not destination.exists()


@pytest.mark.parametrize("has_fd_rename", [True, False])
def test_macos_staging_uses_exclusive_rename_under_resolved_parent(
    tmp_path, monkeypatch, has_fd_rename
):
    parent = (tmp_path / "parent").resolve()
    parent.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(parent, target_is_directory=True)

    def render(root):
        _render(root)
        alias.unlink()
        alias.symlink_to(other, target_is_directory=True)

    def renameatx_np(src_fd, src, dst_fd, dst, flags):
        assert flags == 4
        os.rename(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        return 0

    def renamex_np(src, dst, flags):
        assert flags == 4
        assert os.fsdecode(dst) == str(parent / "project")
        os.rename(src, dst)
        return 0

    libc = (
        SimpleNamespace(renameatx_np=renameatx_np)
        if has_fd_rename
        else SimpleNamespace(renamex_np=renamex_np)
    )
    monkeypatch.setattr(
        atomic_fs, "sys", SimpleNamespace(platform="darwin", executable=sys.executable)
    )
    monkeypatch.setattr(atomic_fs.ctypes, "CDLL", lambda *args, **kwargs: libc)
    staging.stage_create(alias / "project", render)
    assert list(other.iterdir()) == []
    assert (parent / "project/bin/tool").read_bytes() == b"\x00\xff\r\n"


def test_rename_rejects_nul_without_truncating_destination(tmp_path):
    source = tmp_path / "stage"
    source.mkdir()
    with pytest.raises(ScafTransactionError, match="NUL"):
        atomic_fs.rename_directory_noreplace(source, tmp_path / "project\x00suffix")
    assert list(tmp_path.iterdir()) == [source]


def test_create_rejects_nul_destination_before_render(tmp_path):
    def never_render(root):
        pytest.fail("Invalid destination reached rendering")

    with pytest.raises(ScafValidationError, match="NUL"):
        staging.stage_create(tmp_path / "project\x00suffix", never_render)
    assert list(tmp_path.iterdir()) == []


def test_create_fails_closed_when_libc_lacks_exclusive_rename(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic_fs.ctypes, "CDLL", lambda *args, **kwargs: object())
    with pytest.raises(ScafTransactionError, match="Select a local filesystem"):
        staging.stage_create(tmp_path / "project", _render)
    assert list(tmp_path.iterdir()) == []
