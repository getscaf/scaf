import json
import os
import unicodedata
from pathlib import Path
from stat import S_IMODE

import pytest
from support.git_repositories import commit_files, git
from support.transaction_projects import snapshot
from support.update_projects import create_project, make_parent

from scaf_cli import copier_render, transaction_operations, transactions
from scaf_cli.cli import main
from scaf_cli.errors import ScafTransactionError
from scaf_cli.paths import path_key

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
    ),
    pytest.mark.usefixtures("update_scratch"),
]


def _model_project_aliases(monkeypatch, project, model):
    """Resolve existing names by casefold, optionally listing the NFD spelling."""
    if model == "sensitive":
        return
    listdir = os.listdir
    identity = project.stat()

    def in_project(fd):
        if not isinstance(fd, int):
            return False
        entry = os.fstat(fd)
        if os.path.samestat(entry, identity):
            return True
        for base, dirs, _ in os.walk(project):
            if base == str(project) and ".scaf" in dirs:
                dirs.remove(".scaf")
            for name in dirs:
                if os.path.samestat(entry, os.stat(os.path.join(base, name))):
                    return True
        return False

    def resolve(name, fd):
        if fd is None or not in_project(fd):
            return name
        names = listdir(fd)
        if name in names:
            return name
        return next(
            (entry for entry in names if path_key(entry) == path_key(name)), name
        )

    def listed(fd):
        names = listdir(fd)
        if model == "normalizing" and in_project(fd):
            return [unicodedata.normalize("NFD", name) for name in names]
        return names

    def adapt(call):
        def at(name, *args, dir_fd=None):
            return call(resolve(name, dir_fd), *args, dir_fd=dir_fd)

        return at

    def adapt_move(call):
        def at(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            return call(
                resolve(src, src_dir_fd),
                resolve(dst, dst_dir_fd),
                src_dir_fd=src_dir_fd,
                dst_dir_fd=dst_dir_fd,
            )

        return at

    monkeypatch.setattr(os, "listdir", listed)
    for name in ("lstat", "open", "unlink", "mkdir", "rmdir"):
        monkeypatch.setattr(os, name, adapt(getattr(os, name)))
    for name in ("rename", "replace"):
        monkeypatch.setattr(os, name, adapt_move(getattr(os, name)))


class _InterruptedUpdate(BaseException):
    pass


def _rename_template(parent, old, new):
    # Stage the spelling change even when Git detected a casefolding worktree.
    scratch = "template/relocating"
    git(parent, "mv", f"template/{old}", scratch)
    git(parent, "mv", scratch, f"template/{new}")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("secrets.env", "SECRETS.env"),
        ("Conf/secrets.env", "conf/secrets.env"),
        ("secrets.env", "secrets.env"),
    ],
    ids=["file-rename", "directory-rename", "replacement"],
)
def test_update_keeps_private_mode(tmp_path, monkeypatch, capsys, old, new):
    parent = make_parent(tmp_path / "parent", files={old: "TOKEN=1"})
    project = create_project(parent, monkeypatch)
    (project / old).chmod(0o600)
    if old != new:
        _rename_template(parent, old.split("/")[0], new.split("/")[0])
        git(parent, "commit", "-m", "Rename managed path")
    else:
        commit_files(parent, {f"template/{new}": "TOKEN=2"}, "Replace managed file")

    previous_umask = os.umask(0o022)
    try:
        assert main(["update"]) == 0, capsys.readouterr().err
    finally:
        os.umask(previous_umask)
    assert S_IMODE((project / new).stat().st_mode) == 0o600


def _require_normalization_sensitive_filesystem(tmp_path):
    (tmp_path / "é").touch()
    if (tmp_path / "e\u0301").exists():
        pytest.skip("requires normalization-sensitive lookup")


def _model_normalizing_render_scratch(monkeypatch):
    collect = copier_render.collect_files
    lstat = Path.lstat

    def collect_with_normalizing_scratch(root, *args, **kwargs):
        # Model a scratch filesystem that exposes NFD names but also resolves
        # NFC lookups. Do not change the checkout or the live project.
        for path in sorted(root.rglob("*"), key=lambda path: -len(path.parts)):
            decomposed = unicodedata.normalize("NFD", path.name)
            if path.name != decomposed:
                path.rename(path.with_name(decomposed))

        def normalized_lookup(path):
            if path.is_relative_to(root):
                return lstat(
                    root
                    / unicodedata.normalize("NFD", path.relative_to(root).as_posix())
                )
            return lstat(path)

        with monkeypatch.context() as scratch:
            scratch.setattr(Path, "lstat", normalized_lookup)
            return collect(root, *args, **kwargs)

    monkeypatch.setattr(
        copier_render, "collect_files", collect_with_normalizing_scratch
    )


def test_exact_compose_rule_uses_logical_rendered_path(tmp_path, monkeypatch):
    nfc = "café.txt"
    parent = make_parent(
        tmp_path / "parent",
        files={"caf{{ '\\u00e9' }}.txt.jinja": "rendered"},
        manifest={"compose": {nfc: {"strategy": "render"}}},
    )
    _model_normalizing_render_scratch(monkeypatch)

    project = create_project(parent, monkeypatch)
    assert (project / nfc).read_text() == "rendered"
    state = json.loads((project / ".scaf/state.json").read_text())
    assert {entry["path"] for entry in state["files"]} == {nfc}


def test_normalizing_render_scratch_preserves_template_rename(
    tmp_path, monkeypatch, capsys
):
    _require_normalization_sensitive_filesystem(tmp_path)
    nfc = "café.txt"
    nfd = unicodedata.normalize("NFD", nfc)
    old, new = "cafe{{ '\\u0301' }}.txt.jinja", "caf{{ '\\u00e9' }}.txt.jinja"
    parent = make_parent(tmp_path / "parent", files={old: "previous"})
    project = create_project(parent, monkeypatch)
    assert (project / nfd).read_text() == "previous"
    assert not (project / nfc).exists()
    _rename_template(parent, old, new)
    git(parent, "commit", "-m", "Render the NFC spelling")
    _model_normalizing_render_scratch(monkeypatch)

    assert main(["update"]) == 0, capsys.readouterr().err
    assert not (project / nfd).exists()
    assert (project / nfc).read_text() == "previous"
    state = json.loads((project / ".scaf/state.json").read_text())
    assert {entry["path"] for entry in state["files"]} == {nfc}


@pytest.mark.parametrize("model", ["normalizing", "native", "sensitive"])
@pytest.mark.parametrize("action", ["unchanged", "replace", "rename", "crash-delete"])
def test_candidate_normalizes_parent(tmp_path, monkeypatch, capsys, model, action):
    old_parent = "Données"
    new_parent = unicodedata.normalize("NFD", old_parent)
    old = f"{old_parent}/guide.md"
    renaming = action in {"rename", "crash-delete"}
    new = f"{new_parent}/{'GUIDE.md' if renaming else 'guide.md'}"
    if model == "sensitive":
        _require_normalization_sensitive_filesystem(tmp_path)
    if model == "native":
        probe = tmp_path / old_parent
        probe.mkdir()
        if (
            not (tmp_path / new_parent).is_dir()
            or not (tmp_path / old_parent.lower()).is_dir()
        ):
            pytest.skip("requires native normalization-insensitive casefold lookup")

    parent = make_parent(tmp_path / "parent", files={old: "previous"})
    project = create_project(parent, monkeypatch)
    old_directory = (project / old_parent).stat()
    old_file = (project / old).stat()
    before = snapshot(project)
    assert {
        row["path"] for row in json.loads(before[".scaf/state.json"][0])["files"]
    } == {old}
    _rename_template(parent, old_parent, new_parent)
    if renaming:
        _rename_template(parent, f"{new_parent}/guide.md", new)
    candidate = "candidate" if action == "replace" else "previous"
    commit_files(parent, {f"template/{new}": candidate}, "Normalize rendered parent")
    if model != "native":
        _model_project_aliases(monkeypatch, project, model)

    apply = transactions.apply_operation

    def apply_without_moving(root, identifier, op, progress):
        assert op.kind != "rename-dir"
        apply(root, identifier, op, progress)

    if action == "crash-delete":

        def apply_then_crash(root, identifier, op, progress):
            apply(root, identifier, op, progress)
            if op.kind == "delete":
                raise _InterruptedUpdate()

        with monkeypatch.context() as fault:
            fault.setattr(transactions, "apply_operation", apply_then_crash)
            with pytest.raises(_InterruptedUpdate):
                main(["update"])
        assert not (project / old).exists()
        assert list((project / ".scaf/transactions").glob("*.prepared"))
        assert main(["status"]) == 0
        assert "Local changes (potential update conflicts):\n  (none)\n" in (
            capsys.readouterr().out
        )
        assert snapshot(project) == before
        assert not list((project / ".scaf/transactions").glob("*"))

    actual_parent = old_parent
    if model == "sensitive":
        actual_parent = new_parent
    else:
        monkeypatch.setattr(transactions, "apply_operation", apply_without_moving)
    assert main(["update"]) == 0, capsys.readouterr().err
    assert os.path.samestat((project / actual_parent).stat(), old_directory)
    assert snapshot(project)[f"{actual_parent}/{new.rsplit('/', 1)[-1]}"][0] == (
        candidate.encode()
    )
    if model == "sensitive":
        assert not (project / old_parent).exists()
    elif action == "unchanged":
        assert os.path.samestat((project / old).stat(), old_file)
    state = json.loads((project / ".scaf/state.json").read_text())
    assert {row["path"] for row in state["files"]} == {new}
    capsys.readouterr()
    assert main(["status"]) == 0
    assert "Local changes (potential update conflicts):\n  (none)\n" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
@pytest.mark.parametrize("change", [False, True], ids=["same-bytes", "new-bytes"])
@pytest.mark.parametrize("reverse", [False, True], ids=["to-nfd", "to-nfc"])
def test_normalization_only_template_change(
    tmp_path, monkeypatch, capsys, directory, change, reverse
):
    _require_normalization_sensitive_filesystem(tmp_path)
    nfc = "Données" if directory else "café.txt"
    nfd = unicodedata.normalize("NFD", nfc)
    old_top, new_top = (nfd, nfc) if reverse else (nfc, nfd)
    leaf = "/guide.md" if directory else ""
    old, new = old_top + leaf, new_top + leaf
    parent = make_parent(tmp_path / "parent", files={old: "previous"})
    project = create_project(parent, monkeypatch)
    _rename_template(parent, old_top, new_top)
    candidate = "candidate" if change else "previous"
    commit_files(parent, {f"template/{new}": candidate}, "Normalize managed path")

    assert main(["update"]) == 0, capsys.readouterr().err
    assert not (project / old_top).exists()
    assert (project / new).read_text() == candidate


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_normalization_rename_conflicts_with_third_spelling(
    tmp_path, monkeypatch, capsys, directory
):
    _require_normalization_sensitive_filesystem(tmp_path)
    old = "café" if directory else "café.txt"
    new = unicodedata.normalize("NFD", old)
    third = old.upper()
    leaf = "/guide.md" if directory else ""
    parent = make_parent(tmp_path / "parent", files={old + leaf: "previous"})
    project = create_project(parent, monkeypatch)
    user_file = project / (third + leaf)
    if directory:
        try:
            user_file.parent.mkdir()
        except FileExistsError:
            pytest.skip("requires separate case spellings")
    try:
        with user_file.open("x") as output:
            output.write("unmanaged")
    except FileExistsError:
        pytest.skip("requires separate case spellings")
    _rename_template(parent, old, new)
    git(parent, "commit", "-m", "Normalize managed path")
    before = snapshot(project)
    original_entries = {name: (project / name).stat() for name in (old, third)}
    assert main(["status"]) == 0
    previous_status = capsys.readouterr().out
    assert "ambiguous with unmanaged sibling" in previous_status

    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert "Update conflicts:" in error and ascii(third) in error
    assert main(["status"]) == 0
    assert capsys.readouterr().out == previous_status
    assert snapshot(project) == before
    assert not (project / new).exists()
    for name, entry in original_entries.items():
        assert os.path.samestat((project / name).stat(), entry)
    assert not (project / ".scaf/transactions").exists()
    user_file.unlink()
    if directory:
        user_file.parent.rmdir()
    assert main(["status"]) == 0
    assert "Local changes (potential update conflicts):\n  (none)\n" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize("model", ["sensitive", "normalizing"])
def test_case_renamed_directory_with_normalized_leaf(
    tmp_path, monkeypatch, capsys, model
):
    leaf = "café.txt"
    new_leaf = unicodedata.normalize("NFD", leaf)
    parent = make_parent(tmp_path / "parent", files={f"Docs/{leaf}": "previous"})
    project = create_project(parent, monkeypatch)
    directory = (project / "Docs").stat()
    _rename_template(parent, "Docs", "docs")
    _rename_template(parent, f"docs/{leaf}", f"docs/{new_leaf}")
    git(parent, "commit", "-m", "Rename directory and normalize leaf")
    _model_project_aliases(monkeypatch, project, model)

    assert main(["update"]) == 0, capsys.readouterr().err
    assert "Docs" not in os.listdir(project)
    assert os.path.samestat((project / "docs").stat(), directory)
    assert (project / "docs" / new_leaf).read_text() == "previous"


def test_normalized_directory_move_conflicts_with_local_deletion(
    tmp_path, monkeypatch, capsys
):
    _require_normalization_sensitive_filesystem(tmp_path)
    old = "Données"
    new = unicodedata.normalize("NFD", old)
    parent = make_parent(tmp_path / "parent", files={f"{old}/Sub/guide.md": "previous"})
    project = create_project(parent, monkeypatch)
    (project / old / "Sub/guide.md").unlink()
    (project / old / "Sub").rmdir()
    _rename_template(parent, old, new)
    git(parent, "commit", "-m", "Normalize managed directory")
    before = snapshot(project)

    assert main(["update"]) == 2, capsys.readouterr().err
    assert "was deleted locally" in capsys.readouterr().err
    assert snapshot(project) == before


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_distinct_normalized_entries_are_not_one_path(
    tmp_path, monkeypatch, capsys, directory
):
    original = "Données" if directory else "café.txt"
    normalized = unicodedata.normalize("NFD", original)
    leaf = "/guide.md" if directory else ""
    old, new = original + leaf, normalized + leaf
    parent = make_parent(tmp_path / "parent", files={old: "identical"})
    project = create_project(parent, monkeypatch)
    try:
        if directory:
            (project / normalized).mkdir()
        os.link(project / old, project / new)
    except FileExistsError:
        pytest.skip("requires a filesystem that stores both spellings separately")

    _rename_template(parent, original, normalized)
    git(parent, "commit", "-m", "Normalize path")
    before = snapshot(project)
    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert "do not identify one entry" in error
    assert ascii(original) in error and ascii(normalized) in error
    assert snapshot(project) == before
    assert (project / old).samefile(project / new)
    assert not (project / ".scaf/transactions").exists()


@pytest.mark.parametrize("model", ["sensitive", "insensitive", "normalizing"])
@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
@pytest.mark.parametrize(
    "action",
    [
        "untouched",
        "at-new-prior",
        "at-new-candidate",
        "at-new-modified",
        "modified",
        "mode-edit",
        "deleted",
        "rollback-delete",
        "rollback-write",
        "crash-delete",
        "crash-write",
    ],
)
def test_template_case_rename(tmp_path, monkeypatch, capsys, model, directory, action):
    old_top, new_top = ("Données", "données") if directory else ("café.txt", "CAFÉ.txt")
    child = "/naïve.txt" if directory else ""
    old, new = old_top + child, new_top + child
    parent = make_parent(tmp_path / "parent", files={old: "previous"})
    project = create_project(parent, monkeypatch)
    original_file = project / old
    original_file.chmod(0o640)
    original_stat = original_file.stat()
    candidate = "previous" if action == "untouched" else "candidate"
    _rename_template(parent, old_top, new_top)
    commit_files(parent, {f"template/{new}": candidate}, "Rename managed path")

    if action.startswith("at-new"):
        (project / old_top).rename(project / "relocating")
        (project / "relocating").rename(project / new_top)
        if action == "at-new-candidate":
            (project / new).write_text("candidate")
            original_stat = (project / new).stat()
        elif action == "at-new-modified":
            (project / new).write_text("local edit")
    elif action == "modified":
        original_file.write_text("local edit")
    elif action == "mode-edit":
        original_file.chmod(0o740)
    elif action == "deleted":
        original_file.unlink()
    before = snapshot(project)
    _model_project_aliases(monkeypatch, project, model)

    def spellings():
        return {unicodedata.normalize("NFC", name) for name in os.listdir(project)}

    def assert_clean():
        capsys.readouterr()
        assert main(["status"]) == 0
        assert (
            "Local changes (potential update conflicts):\n  (none)\n"
            in capsys.readouterr().out
        )
        assert not list((project / ".scaf/transactions").glob("*"))

    if action in {"at-new-modified", "modified", "mode-edit", "deleted"}:
        assert main(["update"]) == 2
        assert "locally" in capsys.readouterr().err
        assert snapshot(project) == before
        expected = {new_top} if action == "at-new-modified" else {old_top}
        if action == "deleted" and not directory:
            expected = set()
        assert spellings() & {old_top, new_top} == expected
        assert not (project / ".scaf/transactions").exists()
        return

    if action.startswith("at-new"):
        apply = transactions.apply_operation

        def apply_without_deleting(root, identifier, op, progress):
            assert op.kind != "delete"
            apply(root, identifier, op, progress)

        monkeypatch.setattr(transactions, "apply_operation", apply_without_deleting)

    if action.startswith(("rollback-", "crash-")):
        fault_kind = action.split("-")[1]
        apply = transactions.apply_operation

        def apply_then_interrupt(root, identifier, op, progress):
            apply(root, identifier, op, progress)
            if (op.kind, op.path) == (
                fault_kind,
                old if fault_kind == "delete" else new,
            ):
                if action.startswith("crash-"):
                    raise _InterruptedUpdate()
                raise ScafTransactionError("Injected case rename failure")

        with monkeypatch.context() as fault:
            fault.setattr(transactions, "apply_operation", apply_then_interrupt)
            if action.startswith("crash-"):
                with pytest.raises(_InterruptedUpdate):
                    main(["update"])
                assert list((project / ".scaf/transactions").glob("*.prepared"))
            else:
                assert main(["update"]) == 2
                assert "Injected case rename failure" in capsys.readouterr().err
        assert_clean()  # Status triggers cold recovery for the crash cases.
        assert spellings() & {old_top, new_top} == {old_top}
        assert snapshot(project) == before

    assert main(["update"]) == 0
    assert spellings() & {old_top, new_top} == {new_top}
    assert (project / new).read_text() == candidate
    state = json.loads((project / ".scaf/state.json").read_text())
    assert {row["path"] for row in state["files"]} == {new}
    if action == "at-new-candidate":
        assert os.path.samestat((project / new).stat(), original_stat)
        assert (project / new).stat().st_mtime_ns == original_stat.st_mtime_ns
    if action.startswith("at-new"):
        assert (project / new).stat().st_mode == original_stat.st_mode
    assert_clean()


@pytest.mark.parametrize("model", ["sensitive", "insensitive", "normalizing"])
@pytest.mark.parametrize("action", ["different-spelling", "deleted"])
def test_directory_and_leaf_case_rename_conflict_message(
    tmp_path, monkeypatch, capsys, model, action
):
    old = "Docs/A.md"
    parent = make_parent(tmp_path / "parent", files={old: "previous"})
    project = create_project(parent, monkeypatch)
    _rename_template(parent, "Docs", "docs")
    _rename_template(parent, "docs/A.md", "docs/a.md")
    git(parent, "commit", "-m", "Rename managed directory and file")
    if action == "different-spelling":
        (project / old).rename(project / "relocating")
        (project / "relocating").rename(project / "Docs/a.md")
        message = "has a different local spelling"
    else:
        (project / old).unlink()
        message = "was deleted locally"
    before = snapshot(project)
    _model_project_aliases(monkeypatch, project, model)

    assert main(["update"]) == 2
    assert f"{old!r} {message}" in capsys.readouterr().err
    assert snapshot(project) == before
    assert not (project / ".scaf/transactions").exists()


def test_template_case_rename_does_not_adopt_unmanaged_sibling(
    tmp_path, monkeypatch, capsys
):
    parent = make_parent(tmp_path / "parent", files={"old.txt": "previous"})
    project = create_project(parent, monkeypatch)
    try:
        with (project / "OLD.txt").open("x") as other:
            other.write("candidate")
    except FileExistsError:
        pytest.skip("requires a filesystem that stores both spellings separately")
    before = snapshot(project)
    _rename_template(parent, "old.txt", "OLD.txt")
    commit_files(parent, {"template/OLD.txt": "candidate"}, "Rename managed path")

    assert main(["update"]) == 2
    assert "OLD.txt" in capsys.readouterr().err
    assert snapshot(project) == before
    assert not (project / ".scaf/transactions").exists()


@pytest.mark.parametrize("model", ["sensitive", "insensitive", "normalizing"])
def test_cold_recovery_between_directory_rename_steps(tmp_path, monkeypatch, model):
    old, new = "Données/ÉTUDE", "données/étude"
    parent = make_parent(
        tmp_path / "parent", files={f"{old}/a": "old", "Données/z": "removed"}
    )
    project = create_project(parent, monkeypatch)
    original = (project / old).stat()
    before = snapshot(project)
    _rename_template(parent, "Données", "données")
    _rename_template(parent, "données/ÉTUDE", "données/étude")
    (parent / "template/données/z").unlink()
    commit_files(
        parent,
        {f"template/{new}/a": "new", "template/données/added/file": "added"},
        "Rename two directory levels",
    )
    _model_project_aliases(monkeypatch, project, model)
    rename = transaction_operations.rename_directory_noreplace

    def rename_then_crash(source, destination, **kwargs):
        rename(source, destination, **kwargs)
        if source.name == "ÉTUDE" and destination.name.endswith(".scaf-tmp"):
            raise _InterruptedUpdate()

    with monkeypatch.context() as fault:
        fault.setattr(
            transaction_operations, "rename_directory_noreplace", rename_then_crash
        )
        with pytest.raises(_InterruptedUpdate):
            main(["update"])
    assert list((project / ".scaf/transactions").glob("*.prepared"))
    assert main(["status"]) == 0
    assert snapshot(project) == before
    assert os.path.samestat((project / old).stat(), original)
    assert not list(project.rglob("*.scaf-tmp"))
    assert not list((project / ".scaf/transactions").glob("*"))

    assert main(["update"]) == 0
    assert (project / new / "a").read_text() == "new"
    assert (project / "données/added/file").read_text() == "added"
    assert not (project / "données/z").exists()
    assert os.path.samestat((project / new).stat(), original)


def test_case_rename_refuses_replaced_old_inode(tmp_path, monkeypatch, capsys):
    parent = make_parent(tmp_path / "parent", files={"old.txt": "previous"})
    project = create_project(parent, monkeypatch)
    target = project / "old.txt"
    copy = project / "other"
    copy.write_bytes(target.read_bytes())
    copy.chmod(target.stat().st_mode)
    copy_stat = copy.stat()
    _rename_template(parent, "old.txt", "OLD.txt")
    commit_files(parent, {"template/OLD.txt": "candidate"}, "Rename managed file")
    apply = transactions.apply_operation

    def replace_then_apply(root, identifier, op, progress):
        if op.path == "old.txt":
            copy.replace(target)
        apply(root, identifier, op, progress)

    monkeypatch.setattr(transactions, "apply_operation", replace_then_apply)
    assert main(["update"]) == 2
    assert "changed" in capsys.readouterr().err
    assert os.path.samestat(target.stat(), copy_stat)
    assert "OLD.txt" not in os.listdir(project)
    assert not list((project / ".scaf/transactions").glob("*"))


@pytest.mark.parametrize("fault", ["failure", "interruption"])
@pytest.mark.parametrize("at_new", [False, True], ids=["delete", "replace"])
def test_case_rename_with_hard_link_conflicts_before_mutation(
    tmp_path, monkeypatch, capsys, fault, at_new
):
    old, new = "old.txt", "OLD.txt"
    parent = make_parent(tmp_path / "parent", files={old: "previous"})
    project = create_project(parent, monkeypatch)
    _rename_template(parent, old, new)
    commit_files(parent, {f"template/{new}": "candidate"}, "Rename managed file")
    target = project / (new if at_new else old)
    if at_new:
        scratch = project / "relocating"
        (project / old).rename(scratch)
        scratch.rename(target)
    other = project / "personal.txt"
    os.link(target, other)
    original = target.stat()
    before = snapshot(project)
    apply = transactions.apply_operation

    def apply_then_interrupt(root, identifier, op, progress):
        apply(root, identifier, op, progress)
        if op.path == target.name:
            if fault == "interruption":
                raise _InterruptedUpdate()
            raise ScafTransactionError("Injected failure after destructive step")

    monkeypatch.setattr(transactions, "apply_operation", apply_then_interrupt)
    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert "ScafUpdateConflictError:" in error
    assert repr(target.name) in error and "hard link" in error
    assert not (project / ".scaf/transactions").exists()
    assert main(["status"]) == 0
    assert snapshot(project) == before
    assert target.samefile(other)
    assert os.path.samestat(target.stat(), original)


@pytest.mark.parametrize("at_new", [False, True], ids=["delete", "replace"])
def test_case_rename_checks_hard_links_again_at_apply(
    tmp_path, monkeypatch, capsys, at_new
):
    old, new = "old.txt", "OLD.txt"
    parent = make_parent(tmp_path / "parent", files={old: "previous"})
    project = create_project(parent, monkeypatch)
    _rename_template(parent, old, new)
    commit_files(parent, {f"template/{new}": "candidate"}, "Rename managed file")
    target = project / (new if at_new else old)
    if at_new:
        scratch = project / "relocating"
        (project / old).rename(scratch)
        scratch.rename(target)
    other = project / "personal.txt"
    before = snapshot(project)
    apply = transactions.apply_operation

    def link_then_apply(root, identifier, op, progress):
        if op.path == target.name:
            os.link(target, other)
        apply(root, identifier, op, progress)

    monkeypatch.setattr(transactions, "apply_operation", link_then_apply)
    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert target.name in error and "hard link" in error
    assert not list((project / ".scaf/transactions").glob("*"))
    assert snapshot(project) == {**before, other.name: before[target.name]}
    assert target.samefile(other)


def test_directory_case_rename_refuses_hard_linked_removal(
    tmp_path, monkeypatch, capsys
):
    parent = make_parent(
        tmp_path / "parent", files={"Docs/a": "keep", "Docs/z": "drop"}
    )
    project = create_project(parent, monkeypatch)
    target = project / "Docs/z"
    other = project / "personal.txt"
    os.link(target, other)
    before = snapshot(project)
    _rename_template(parent, "Docs", "docs")
    (parent / "template/docs/z").unlink()
    git(parent, "add", "-A")
    git(parent, "commit", "-m", "Rename directory and remove managed file")

    assert main(["update"]) == 2
    error = capsys.readouterr().err
    assert "ScafUpdateConflictError:" in error
    assert "'Docs/z'" in error and "hard link" in error
    assert snapshot(project) == before
    assert target.samefile(other)


@pytest.mark.parametrize("delete", [False, True], ids=["replace", "delete"])
def test_ordinary_managed_mutation_still_allows_hard_links(
    tmp_path, monkeypatch, delete
):
    path = "managed.txt"
    parent = make_parent(tmp_path / "parent", files={path: "previous"})
    project = create_project(parent, monkeypatch)
    target = project / path
    other = project / "personal.txt"
    os.link(target, other)
    if delete:
        git(parent, "rm", f"template/{path}")
        git(parent, "commit", "-m", "Remove managed file")
    else:
        commit_files(parent, {f"template/{path}": "candidate"}, "Replace managed file")
    assert main(["update"]) == 0
    if delete:
        assert not target.exists()
    else:
        assert target.read_text() == "candidate"
        assert not target.samefile(other)
    assert other.read_text() == "previous"


def test_case_rename_does_not_move_unmanaged_contents(tmp_path, monkeypatch, capsys):
    parent = make_parent(tmp_path / "parent", files={"Docs/a": "previous"})
    project = create_project(parent, monkeypatch)
    (project / "Docs/local").write_text("local")
    before = snapshot(project)
    _rename_template(parent, "Docs", "docs")
    commit_files(parent, {"template/docs/a": "candidate"}, "Rename managed directory")

    assert main(["update"]) == 2
    assert "Unmanaged entry 'local'" in capsys.readouterr().err
    assert snapshot(project) == before
    assert not (project / ".scaf/transactions").exists()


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
    _model_project_aliases(monkeypatch, project, "normalizing")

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
    (project / "notes.txt").rename(project / "relocating")
    (project / "relocating").rename(project / "NOTES.txt")
    _model_project_aliases(monkeypatch, project, "insensitive")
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
        assert ascii(name) in error and ascii(alias) in error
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
    _model_project_aliases(monkeypatch, project, "insensitive")
    apply = transactions.apply_operation

    def rename_then_apply(root, identifier, op, progress):
        if op.path == path:
            assert op.kind == mutation
            (project / name).rename(project / "relocating")
            (project / "relocating").rename(project / name.upper())
        return apply(root, identifier, op, progress)

    monkeypatch.setattr(transactions, "apply_operation", rename_then_apply)
    capsys.readouterr()
    assert main(["update"]) == 2
    assert name.upper() in capsys.readouterr().err
    assert name not in os.listdir(project)
    assert (project / name.upper() / child).read_text() == "user notes"
