import os

import pytest

from scaf_cli.errors import ScafTemplateError, ScafValidationError
from scaf_cli.inventory import collect_files
from scaf_cli.managed_paths import inspect_managed_path, require_safe_ancestors


def test_inventory_preserves_bytes_modes_and_posix_path_order(tmp_path):
    (tmp_path / "a").mkdir()
    script = tmp_path / "a" / "run"
    script.write_bytes(b"#!/bin/sh\r\n")
    script.chmod(0o751)
    binary = tmp_path / "a.bin"
    binary.write_bytes(b"\xff\x00")
    binary.chmod(0o640)

    files = collect_files(tmp_path)

    assert list(files) == ["a.bin", "a/run"]
    assert files["a/run"].path == "a/run"
    assert files["a/run"].kind == "text"
    assert files["a/run"].text == "#!/bin/sh\r\n"
    assert files["a/run"].mode == 0o751
    assert files["a.bin"].mode == 0o640
    assert files["a.bin"].kind == "binary"
    assert files["a.bin"].content == b"\xff\x00"
    with pytest.raises(ScafTemplateError, match="Binary file 'a.bin'"):
        _ = files["a.bin"].text


def test_path_facts_distinguish_leaf_types_without_following_links(tmp_path):
    (tmp_path / "dir").mkdir()
    path = tmp_path / "dir/run"
    path.touch(mode=0o750)
    path.chmod(0o750)
    (tmp_path / "broken").symlink_to("missing")
    os.mkfifo(tmp_path / "fifo")

    assert inspect_managed_path(tmp_path, "dir").kind == "directory"
    facts = inspect_managed_path(tmp_path, "dir/run")
    assert (facts.path, facts.kind, facts.mode) == (path, "regular", 0o750)
    assert inspect_managed_path(tmp_path, "broken").kind == "symlink"
    assert inspect_managed_path(tmp_path, "fifo").kind == "other"
    facts = inspect_managed_path(tmp_path, "missing/subdir/future")
    assert (facts.path, facts.kind, facts.mode) == (
        tmp_path / "missing/subdir/future",
        "missing",
        None,
    )


@pytest.mark.parametrize("ancestor", ["link", "file"])
def test_rejects_non_directory_ancestors(tmp_path, ancestor):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to("real", target_is_directory=True)
    (tmp_path / "file").touch()

    with pytest.raises(ScafValidationError, match=ancestor):
        require_safe_ancestors(tmp_path, f"{ancestor}/target")
    with pytest.raises(ScafValidationError, match=ancestor):
        inspect_managed_path(tmp_path, f"{ancestor}/target")


def test_allows_existing_and_not_yet_created_directories(tmp_path):
    (tmp_path / "real").mkdir()
    require_safe_ancestors(tmp_path, "real/new/target")


def test_refuses_symlinked_project_root(tmp_path):
    (tmp_path / "real").mkdir()
    root = tmp_path / "link"
    root.symlink_to("real", target_is_directory=True)
    with pytest.raises(ScafValidationError, match="link"):
        require_safe_ancestors(root, "target")


@pytest.mark.parametrize("path", ["../escape", "/absolute", "", r"dir\file"])
def test_refuses_invalid_managed_paths(tmp_path, path):
    with pytest.raises(ScafValidationError, match="Invalid"):
        inspect_managed_path(tmp_path, path)
