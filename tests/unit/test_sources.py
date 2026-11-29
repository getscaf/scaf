from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from support.git_repositories import (
    commit_files,
    create_branch,
    create_tag,
    git,
    init_repository,
)

from scaf_cli.errors import ScafResolveError
from scaf_cli.sources import ResolutionWorkspace, normalize_copier_git_locator

pytestmark = pytest.mark.usefixtures("isolate_git_config")


@pytest.fixture
def repository(tmp_path, isolate_git_config):
    repo = init_repository(tmp_path / "template")
    first = commit_files(repo, {"scaf.yaml": "first\n"}, "first")
    head = commit_files(repo, {"scaf.yaml": "second\n"}, "second")
    return repo, first, head


def test_relative_parent_uses_invocation_directory(tmp_path, repository, monkeypatch):
    repo, _, head = repository
    monkeypatch.chdir(repo)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve("./template", None, tmp_path)
        assert source.root.is_relative_to(workspace.root)
        assert source.resolved_locator == str(repo)
        assert source.commit == head


def test_relative_child_uses_original_parent_root_when_parent_is_detached(
    tmp_path, repository
):
    repo, first, _ = repository
    child = init_repository(tmp_path / "child")
    child_head = commit_files(child, {"copier.yaml": "{}\n"}, "child")
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        parent = workspace.resolve(str(repo), first, tmp_path)
        assert parent.root != repo
        assert (parent.root / "scaf.yaml").read_text() == "first\n"
        source = workspace.resolve(".././child", None, Path(parent.resolved_locator))
        assert (source.locator, source.resolved_locator) == ("../child", str(child))
        assert source.commit == child_head


@pytest.mark.parametrize("name", ["owner:repo", "git+repo", "~template"])
def test_normalized_relative_path_does_not_become_a_different_locator(tmp_path, name):
    repo = init_repository(tmp_path / name)
    head = commit_files(repo, {"copier.yaml": "{}\n"}, "child")
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(f"./{name}", None, tmp_path)
        assert source.locator == f"./{name}"
        assert workspace.resolve(source.locator, None, tmp_path).commit == head


def test_relative_locator_resolves_symlinks_before_parent_segments(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = elsewhere / "nested"
    target.mkdir()
    (parent / "link").symlink_to(target, target_is_directory=True)
    expected = init_repository(elsewhere / "child")
    decoy = init_repository(parent / "child")
    head = commit_files(expected, {"copier.yaml": "{}\n"}, "expected")
    commit_files(decoy, {"copier.yaml": "# wrong repository\n"}, "decoy")
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve("link/../child", None, parent)
        assert source.resolved_locator == str(expected)
        assert source.locator == "link/../child"
        assert workspace.resolve(source.locator, None, parent).commit == head


def test_absolute_path_is_canonicalized(tmp_path, repository):
    repo, _, _ = repository
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(alias), None, repo)
        assert source.locator == source.resolved_locator == str(repo)


@pytest.mark.parametrize(
    ("locator", "normalized"),
    [
        ("gh:owner/repo", "https://github.com/owner/repo.git"),
        ("gh:/owner/repo.git", "https://github.com/owner/repo.git"),
        ("gl:owner/repo", "https://gitlab.com/owner/repo.git"),
        ("gl:/owner/repo.git", "https://gitlab.com/owner/repo.git"),
        (
            "git+https://example.com/owner/repo.git",
            "https://example.com/owner/repo.git",
        ),
    ],
)
def test_normalizes_copier_git_locator(locator, normalized):
    assert normalize_copier_git_locator(locator) == normalized


def test_shortcut_preserves_original_locator(tmp_path, repository, monkeypatch):
    repo, _, head = repository
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repo.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve("gh:owner/repo", None, tmp_path)
        assert source.locator == "gh:owner/repo"
        assert source.resolved_locator == "https://github.com/owner/repo.git"
        assert source.commit == head


def test_file_remote_handles_branches_tags_and_head(tmp_path, repository, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "clone.defaultRemoteName")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "upstream")
    repo, first, head = repository
    create_branch(repo, "release", first)
    create_tag(repo, "release", head, annotated=True)
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(repo), str(bare))
    scratch = tmp_path / "workspace"
    with ResolutionWorkspace(scratch) as workspace:
        with pytest.raises(ScafResolveError, match="release"):
            workspace.resolve(bare.as_uri(), "release", tmp_path)
        for ref, kind, commit, content in [
            ("refs/heads/release", "branch", first, "first\n"),
            ("refs/tags/release", "tag", head, "second\n"),
            ("HEAD", "branch", head, "second\n"),
        ]:
            source = workspace.resolve(bare.as_uri(), ref, tmp_path)
            assert source.root.is_relative_to(scratch)
            assert (source.selector_kind, source.selected_ref, source.commit) == (
                kind,
                ref.removeprefix("refs/heads/").removeprefix("refs/tags/"),
                commit,
            )
            assert (source.root / "scaf.yaml").read_text() == content
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("real_head_branch", [True, False])
def test_remote_distinguishes_real_head_branch_from_default_alias(
    tmp_path, repository, real_head_branch
):
    repo, first, head = repository
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(repo), str(bare))
    if real_head_branch:
        # Git's porcelain reserves HEAD, but servers can advertise this exact ref.
        git(bare, "update-ref", "refs/heads/HEAD", first)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        assert workspace.resolve(bare.as_uri(), "HEAD", tmp_path).commit == head
        if real_head_branch:
            source = workspace.resolve(bare.as_uri(), "refs/heads/HEAD", tmp_path)
            assert (source.selector_kind, source.selected_ref, source.commit) == (
                "branch",
                "HEAD",
                first,
            )
        else:
            with pytest.raises(ScafResolveError, match="refs/heads/HEAD"):
                workspace.resolve(bare.as_uri(), "refs/heads/HEAD", tmp_path)


def test_remote_without_default_head_can_resolve_a_branch_or_tag(tmp_path, repository):
    repo, first, head = repository
    create_tag(repo, "1.0", first)
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(repo), str(bare))
    git(bare, "symbolic-ref", "HEAD", "refs/heads/missing")
    git(bare, "update-ref", "refs/tags/HEAD", first)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(bare.as_uri(), "main", tmp_path)
        assert source.commit == head
        source = workspace.resolve(bare.as_uri(), None, tmp_path)
        assert source.commit == first
        with pytest.raises(ScafResolveError, match="HEAD"):
            workspace.resolve(bare.as_uri(), "HEAD", tmp_path)


def test_bare_path_error_suggests_file_url(tmp_path, repository):
    repo, _, _ = repository
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(repo), str(bare))
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        with pytest.raises(ScafResolveError, match="file://"):
            workspace.resolve(str(bare), None, tmp_path)


@pytest.mark.parametrize("state", ["tracked", "staged", "untracked"])
def test_rejects_dirty_local_repository(tmp_path, repository, state):
    repo, _, _ = repository
    if state == "untracked":
        git(repo, "config", "status.showUntrackedFiles", "no")
        (repo / "extra").write_text("untracked\n")
    else:
        (repo / "scaf.yaml").write_text("dirty\n")
        if state == "staged":
            git(repo, "add", "scaf.yaml")
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        with pytest.raises(ScafResolveError, match="dirty"):
            workspace.resolve(str(repo), None, tmp_path)


def test_committed_checkout_excludes_ignored_template_files(tmp_path, repository):
    repo, _, _ = repository
    head = commit_files(repo, {".gitignore": "copier.yaml\n"}, "ignore local config")
    (repo / "copier.yaml").write_text("# uncommitted template config\n")
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(repo), None, tmp_path)
        assert source.commit == head
        assert not (source.root / "copier.yaml").exists()
    assert not source.root.exists()
    assert (repo / "copier.yaml").is_file()


@pytest.mark.parametrize("flag", ["assume-unchanged", "skip-worktree"])
@pytest.mark.parametrize("change", ["edit", "delete"])
def test_hidden_tracked_changes_are_dirty(tmp_path, repository, flag, change):
    repo, _, _ = repository
    filename = "hidden file\ntracked"
    head = commit_files(repo, {filename: "committed\n"}, "track hidden file")
    git(repo, "update-index", f"--{flag}", "--", filename)
    flags_before = git(repo, "ls-files", "-v", "--", filename)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        assert workspace.resolve(str(repo), None, tmp_path).commit == head
        path = repo / filename
        if change == "edit":
            path.write_text("modified\n")
        else:
            path.unlink()
        assert git(repo, "status", "--porcelain") == ""
        with pytest.raises(ScafResolveError, match="dirty"):
            workspace.resolve(str(repo), None, tmp_path)
        source = workspace.resolve(str(repo), None, tmp_path, require_clean=False)
        assert (source.root / filename).read_text() == "committed\n"
    assert git(repo, "ls-files", "-v", "--", filename) == flags_before


def test_clean_sparse_worktree_resolves_to_complete_checkout(tmp_path, repository):
    repo, _, _ = repository
    omitted = "excluded/file\r\nname"
    head = commit_files(
        repo, {"kept/file": "kept\n", omitted: "committed\n"}, "sparse content"
    )
    git(repo, "sparse-checkout", "set", "--cone", "--sparse-index", "kept")
    assert not (repo / omitted).exists()
    assert git(repo, "status", "--porcelain") == ""
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(repo), None, tmp_path)
        assert source.commit == head
        assert (source.root / omitted).read_text() == "committed\n"
    assert not (repo / omitted).exists()

    # A sparse omission must not hide edits to a file that is present.
    tracked = repo / "kept/file"
    git(repo, "update-index", "--assume-unchanged", "kept/file")
    tracked.write_text("modified\n")
    assert git(repo, "status", "--porcelain") == ""
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        with pytest.raises(ScafResolveError, match="dirty"):
            workspace.resolve(str(repo), None, tmp_path)


def test_cleanliness_check_ignores_its_own_scratch_index(tmp_path, repository):
    repo, _, head = repository
    git(repo, "update-index", "--assume-unchanged", "scaf.yaml")
    scratch = repo / "workspace"
    with ResolutionWorkspace(scratch) as workspace:
        source = workspace.resolve(str(repo), None, tmp_path)
        assert source.commit == head
        assert source.root.is_relative_to(scratch)
    assert list(scratch.iterdir()) == []
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("state", ["missing", "non-git", "unborn", "nested"])
def test_rejects_local_paths_without_their_own_committed_tree(
    tmp_path, repository, state
):
    repo, _, _ = repository
    path = tmp_path / "invalid"
    if state == "non-git":
        path.mkdir()
    elif state == "unborn":
        init_repository(path)
    elif state == "nested":
        path = repo / "nested"
        path.mkdir()
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        with pytest.raises(ScafResolveError, match="invalid|nested"):
            workspace.resolve(str(path), None, tmp_path)


def test_omitted_ref_selects_highest_final_pep440_release(tmp_path, repository):
    repo, first, head = repository
    for tag in ("1.9", "3.0rc1", "banana"):
        create_tag(repo, tag, head)
    create_tag(repo, "v1.10", first, annotated=True)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(repo), None, tmp_path)
        assert (source.requested_ref, source.selector_kind) == (None, "omitted")
        assert (source.selected_ref, source.commit) == ("v1.10", first)


def test_equivalent_versions_keep_git_tag_order(tmp_path, repository):
    repo, first, head = repository
    create_tag(repo, "v1.0", head)
    create_tag(repo, "1.0", first)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(repo), None, tmp_path)
        assert (source.selected_ref, source.commit) == ("1.0", first)


def test_omitted_ref_falls_back_to_head_without_final_tags(tmp_path, repository):
    repo, first, head = repository
    for tag in ("v2.dev0", "2.0rc1", "latest"):
        create_tag(repo, tag, first)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(repo), None, tmp_path)
        assert (source.selector_kind, source.selected_ref, source.commit) == (
            "omitted",
            "HEAD",
            head,
        )


def test_same_named_branch_and_tag_require_qualification(tmp_path, repository):
    repo, first, head = repository
    create_branch(repo, "stable", first)
    create_tag(repo, "stable", head, annotated=True)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        with pytest.raises(ScafResolveError, match="ambiguous|Ambiguous"):
            workspace.resolve(str(repo), "stable", tmp_path)
        branch = workspace.resolve(str(repo), "refs/heads/stable", tmp_path)
        tag = workspace.resolve(str(repo), "refs/tags/stable", tmp_path)
        assert (branch.selector_kind, branch.selected_ref, branch.commit) == (
            "branch",
            "stable",
            first,
        )
        assert (tag.selector_kind, tag.selected_ref, tag.commit) == (
            "tag",
            "stable",
            head,
        )


@pytest.mark.parametrize("abbreviated", [False, True])
def test_commit_selector_stores_full_object_id(tmp_path, repository, abbreviated):
    repo, first, _ = repository
    ref = first[:12] if abbreviated else first
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(repo), ref, tmp_path)
        assert (source.requested_ref, source.selector_kind, source.commit) == (
            ref,
            "commit",
            first,
        )
        assert source.selected_ref == first


@pytest.mark.parametrize("ref", ["~1.0", "HEAD~1", "refs/heads/missing"])
def test_missing_literal_ref_does_not_expand_as_git_expression(
    tmp_path, repository, ref
):
    repo, first, _ = repository
    create_tag(repo, "1.0", first)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        with pytest.raises(ScafResolveError) as error:
            workspace.resolve(str(repo), ref, tmp_path)
        assert ref in str(error.value)
        assert str(repo) in str(error.value)


def test_dispatch_reads_committed_files_even_when_working_tree_is_dirty(
    tmp_path, repository
):
    repo, _, head = repository
    (repo / "scaf.yaml").write_text("dirty\n")
    (repo / "extra").write_text("untracked\n")
    scratch = tmp_path / "workspace"
    with ResolutionWorkspace(scratch) as workspace:
        source = workspace.resolve(str(repo), "HEAD", tmp_path, require_clean=False)
        assert source.commit == head
        assert source.root.is_relative_to(scratch)
        assert (source.root / "scaf.yaml").read_text() == "second\n"
        assert not (source.root / "extra").exists()
    assert not source.root.exists()
    assert (repo / "scaf.yaml").read_text() == "dirty\n"


def test_repo_environment_cannot_redirect_checkout_to_local_worktree(
    tmp_path, repository, monkeypatch
):
    repo, first, head = repository
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(repo), first, tmp_path)
        assert git(repo, "rev-parse", "HEAD") == head
        assert (source.root / "scaf.yaml").read_text() == "first\n"
    assert (repo / "scaf.yaml").read_text() == "second\n"


@pytest.mark.parametrize("change", ["moved", "missing"])
def test_locked_tag_must_still_point_to_locked_commit(tmp_path, repository, change):
    repo, first, head = repository
    if change == "moved":
        create_tag(repo, "1.0", head, annotated=True)
    create_branch(repo, "1.0", first)
    create_tag(repo, "2.0", head)
    with ResolutionWorkspace(tmp_path / "workspace") as workspace:
        source = workspace.resolve(str(repo), None, tmp_path)
        workspace.verify_locked_tag(source, "2.0", head)
        with pytest.raises(ScafResolveError, match="1.0"):
            workspace.verify_locked_tag(source, "1.0", first)


def test_exception_cleans_owned_contexts_without_touching_local_repo(
    tmp_path, repository
):
    repo, first, head = repository
    scratch = tmp_path / "workspace"
    with pytest.raises(RuntimeError, match="abort"):
        with ResolutionWorkspace(scratch) as workspace:
            snapshot = Path(workspace.enter_context(TemporaryDirectory(dir=tmp_path)))
            source = workspace.resolve(str(repo), first, tmp_path)
            assert source.root.is_relative_to(scratch)
            assert source.root.exists() and snapshot.exists()
            raise RuntimeError("abort")
    assert not snapshot.exists()
    assert not list(scratch.iterdir())
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "status", "--porcelain") == ""
