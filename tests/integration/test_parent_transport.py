import copier
import pytest
from plumbum import ProcessExecutionError
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, create_tag, git, init_repository
from support.transaction_projects import load_project_state

from scaf_cli.cli import main

pytestmark = pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
)

_RELATIVE_CHILD = "dependencies: [{name: child, repo: ../child}]\n"
_RELATIVE_CHILD_ERROR = (
    "ScafResolveError: Child 'child' has a relative repo '../child'; "
    "use a Git URL or an absolute path with a remote Compose parent.\n"
)


def _parent(path, manifest="{}\n"):
    return create_copier_template(
        path,
        {"_subdirectory": "template"},
        {"scaf.yaml": manifest, "template/parent": "parent"},
    )


@pytest.mark.parametrize("transport", ["file", "git+path"])
def test_git_transport_rejects_relative_children_consistently(
    tmp_path, isolate_git_config, capsys, transport
):
    source = _parent(tmp_path / "parent", _RELATIVE_CHILD)
    create_copier_template(tmp_path / "child", {}, {"child": "child"})
    assert git(source, "status", "--porcelain") == ""
    repo = source.as_uri() if transport == "file" else f"git+{source}"
    destination = tmp_path / "output"
    for args in (
        ["create", repo, str(destination), "--defaults"],
        ["preview", repo, "--defaults"],
        ["validate", repo],
    ):
        assert main(args) == 2
        assert capsys.readouterr().err == _RELATIVE_CHILD_ERROR
    assert not destination.exists()


def test_explicit_git_local_path_is_locked_and_used_by_update(
    tmp_path, isolate_git_config, monkeypatch, capsys
):
    source = _parent(tmp_path / "parent")
    release = git(source, "rev-parse", "HEAD")
    create_tag(source, "v1.0.0", release)
    commit_files(source, {"template/parent": "next"}, "Change parent output")
    monkeypatch.chdir(tmp_path)
    destination = tmp_path / "output"
    assert main(["create", "git+./parent", str(destination), "--defaults"]) == 0
    assert (destination / "parent").read_text() == "parent"
    state = load_project_state(destination)
    assert (
        state.manifest["parent"]["repo"]
        == state.lock["parent"]["repo"]
        == f"git+{source}"
    )
    assert state.lock["parent"]["commit"] == release

    (source / "template/parent").write_text("uncommitted")
    monkeypatch.chdir(destination)
    assert main(["update", "--vcs-ref", "HEAD"]) == 0
    assert (destination / "parent").read_text() == "next"
    assert load_project_state(destination).lock["parent"]["repo"] == f"git+{source}"

    create_copier_template(tmp_path / "child", {}, {"child": "child"})
    commit_files(source, {"scaf.yaml": _RELATIVE_CHILD}, "Add relative child")
    capsys.readouterr()
    assert main(["update"]) == 2
    assert capsys.readouterr().err == _RELATIVE_CHILD_ERROR
    assert (destination / "parent").read_text() == "next"
    assert not (destination / "child").exists()


def test_git_plus_subdirectory_with_nonexistent_ref_is_not_a_single_template(
    tmp_path, isolate_git_config, capsys
):
    root = init_repository(tmp_path / "repo")
    commit_files(
        root, {"template/copier.yaml": "{}\n", "template/file": "data"}, "Add template"
    )
    repo = f"git+{root / 'template'}"
    ref = "nonexistent"
    with pytest.raises(ProcessExecutionError):
        copier.run_copy(
            repo, tmp_path / "native", vcs_ref=ref, defaults=True, quiet=True
        )
    capsys.readouterr()

    output = tmp_path / "output"
    assert main(["create", repo, str(output), "--defaults", "--vcs-ref", ref]) == 2
    stderr = capsys.readouterr().err
    assert "ScafResolveError: " in stderr
    assert "must be the root of its Git repository" in stderr
    assert not output.exists()
