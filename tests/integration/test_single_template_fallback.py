import sys
import sysconfig
import tempfile
from pathlib import Path

import copier
import pytest
from copier.vcs import DirtyLocalWarning
from plumbum import local
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, git

from scaf_cli.cli import main
from scaf_cli.copier_compat import Copier81Compatibility

pytestmark = pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning"
)


def create(source, destination, *options):
    return main(["create", str(source), str(destination), *options])


def test_non_git_fallback_uses_trusted_copier_and_real_destination(
    tmp_path, monkeypatch
):
    source = tmp_path / "template"
    source.mkdir()
    (source / "copier.yaml").write_text(
        "label: default\n_jinja_extensions: [jinja2.ext.do]\n_tasks: [[black, --version], [isort, --version]]\n"
    )
    (source / "name.jinja").write_text(
        "{% set v = [] %}{% do v.append(label) %}{{ _folder_name }}: {{ v[0] }}"
    )
    (source / "{{ _copier_conf.answers_file }}.jinja").write_text(
        "{{ _copier_answers | to_nice_yaml }}"
    )
    (tmp_path / "answers").write_text("label: supplied\n")
    scripts = Path(sysconfig.get_path("scripts"))
    assert all((scripts / tool).is_file() for tool in ("black", "isort"))
    caller_path = str(tmp_path)
    monkeypatch.setenv("PATH", caller_path)
    with local.env(PATH=caller_path):
        destination = tmp_path / "project"
        assert (
            create(
                source,
                destination,
                "--defaults",
                "--answers-file",
                str(tmp_path / "answers"),
            )
            == 0
        )
        assert local.env["PATH"] == caller_path
    assert not (destination / ".scaf").exists()
    assert (destination / "name").read_text() == "project: supplied"
    assert "label: supplied" in (destination / ".copier-answers.yml").read_text()


@pytest.fixture
def copier_scratch(tmp_path, monkeypatch, isolate_git_config):
    scratch = tmp_path / "temporary"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", None)
    # Copier's synthetic dirty-HEAD commit needs an identity in its clone.
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Scaf Tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "scaf-tests@example.invalid")
    yield scratch
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("ref", [None, "HEAD", "v1.0.0"])
def test_git_fallback_renders_dirty_head_but_not_dirty_tag(
    copier_scratch, tmp_path, ref
):
    source = create_copier_template(
        tmp_path / "template",
        {},
        {
            "value": "committed",
            "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers | to_nice_yaml }}",
        },
    )
    if ref == "v1.0.0":
        git(source, "tag", ref)
    (source / "value").write_text("dirty")
    destination = tmp_path / "output"
    args = ("--defaults",) if ref is None else ("--defaults", "--vcs-ref", ref)
    if ref == "v1.0.0":
        assert create(source, destination, *args) == 0
        assert (destination / "value").read_text() == "committed"
    else:
        with pytest.warns(DirtyLocalWarning):
            assert create(source, destination, *args) == 0
        assert (destination / "value").read_text() == "dirty"
    assert f"_src_path: {source}" in (destination / ".copier-answers.yml").read_text()


def test_moved_branch_renders_inspected_commit(
    tmp_path, isolate_git_config, monkeypatch
):
    source = create_copier_template(tmp_path / "template", {}, {"value": "inspected"})
    git(source, "branch", "moving")
    commit_files(
        source, {"value": "later", "scaf.yaml": "dependencies: []\n"}, "Add Compose"
    )
    run_copy = copier.Worker.run_copy

    def move_branch(worker):
        git(source, "branch", "-f", "moving", "main")
        return run_copy(worker)

    monkeypatch.setattr(copier.Worker, "run_copy", move_branch)
    destination = tmp_path / "output"
    assert create(source, destination, "--defaults", "--vcs-ref", "moving") == 0
    assert (destination / "value").read_text() == "inspected"
    assert not (destination / "scaf.yaml").exists()


def test_local_head_renders_same_snapshot_after_manifest_arrives(
    copier_scratch, tmp_path, monkeypatch
):
    source = create_copier_template(tmp_path / "template", {}, {"value": "inspected"})
    snapshot = getattr(Copier81Compatibility, "template_snapshot", None)

    def add_manifest(worker):
        root = snapshot(worker)
        commit_files(
            source, {"value": "later", "scaf.yaml": "dependencies: []\n"}, "Add Compose"
        )
        return root

    monkeypatch.setattr(
        Copier81Compatibility,
        "template_snapshot",
        staticmethod(add_manifest),
        raising=False,
    )
    destination = tmp_path / "output"
    assert create(source, destination, "--defaults", "--vcs-ref", "HEAD") == 0
    assert (source / "scaf.yaml").exists()
    assert (destination / "value").read_text() == "inspected"
    assert not (destination / "scaf.yaml").exists()


@pytest.mark.parametrize(
    "problem", ["task", "missing-task", "interrupt", "minimum", "extension"]
)
def test_fallback_errors_are_actionable_and_clean_clones(
    copier_scratch, tmp_path, monkeypatch, capsys, problem
):
    config, message = {
        "task": ({"_tasks": [[sys.executable, "-c", "raise SystemExit(19)"]]}, "19"),
        "missing-task": (
            {"_tasks": [["scaf-test-command-that-does-not-exist"]]},
            "scaf-test-command-that-does-not-exist",
        ),
        "interrupt": ({"question": "default"}, "Execution stopped by user"),
        "minimum": ({"_min_copier_version": "99.0.0"}, "99.0.0"),
        "extension": (
            {"_jinja_extensions": ["missing_scaf_test_extension"]},
            "missing_scaf_test_extension",
        ),
    }[problem]
    if problem == "interrupt":

        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        monkeypatch.setattr("copier.main.unsafe_prompt", interrupt)
    source = create_copier_template(
        tmp_path / "template", config, {"file.jinja": "file"}
    )
    destination = tmp_path / "output"
    assert create(source, destination, "--vcs-ref", "HEAD") == 2
    stderr = capsys.readouterr().err
    assert "ScafTemplateError: " in stderr
    assert message in stderr
    assert "Traceback" not in stderr
    assert not destination.exists()


@pytest.mark.parametrize("conflict", [False, True])
def test_answer_file_and_injected_values_merge_before_copy(tmp_path, conflict):
    from scaf_cli.create import CreateOptions, create_project
    from scaf_cli.errors import ScafAnswerError

    source = tmp_path / "template"
    source.mkdir()
    (source / "copier.yaml").write_text("one: unused\ntwo: unused\n")
    (source / "value.jinja").write_text("{{ one }} {{ two }}")
    (tmp_path / "answers").write_text("one: file\n")
    options = CreateOptions(
        "template",
        Path("output"),
        None,
        Path("answers"),
        True,
        {"one": "different" if conflict else "file", "two": "injected"},
    )
    destination = tmp_path / "output"
    if conflict:
        with pytest.raises(ScafAnswerError, match="one"):
            create_project(options, invocation_dir=tmp_path)
        assert not destination.exists()
    else:
        create_project(options, invocation_dir=tmp_path)
        assert (destination / "value").read_text() == "file injected"


def test_failed_copier_checkout_leaves_no_clone(copier_scratch, tmp_path, capsys):
    source = create_copier_template(tmp_path / "template", {}, {"value": "committed"})
    commit = git(source, "rev-parse", "HEAD")
    (source / ".gitmodules").write_text(
        '[submodule "missing"]\n\tpath = missing\n\turl = ./does-not-exist\n'
    )
    git(source, "update-index", "--add", "--cacheinfo", f"160000,{commit},missing")
    git(source, "add", ".gitmodules")
    git(source, "commit", "-m", "Add broken submodule")
    (source / "missing").mkdir()
    assert not git(source, "status", "--porcelain")
    destination = tmp_path / "output"
    assert create(source, destination, "--defaults", "--vcs-ref", "HEAD") == 2
    assert "ScafResolveError: " in capsys.readouterr().err
    assert not destination.exists()


def test_file_url_without_git_suffix_falls_back_at_the_inspected_ref(
    tmp_path, isolate_git_config
):
    source = create_copier_template(tmp_path / "template", {}, {"value": "committed"})
    git(source, "tag", "v1.0.0")
    commit_files(source, {"value": "later"}, "Change value")
    destination = tmp_path / "output"
    assert (
        create(source.as_uri(), destination, "--defaults", "--vcs-ref", "v1.0.0") == 0
    )
    assert (destination / "value").read_text() == "committed"


def test_direct_bare_repo_requires_file_url(tmp_path, isolate_git_config, capsys):
    source = create_copier_template(tmp_path / "template", {}, {"value": "committed"})
    bare = tmp_path / "template.git"
    git(tmp_path, "clone", "--bare", str(source), str(bare))
    destination = tmp_path / "output"
    assert create(bare, destination, "--defaults") == 2
    stderr = capsys.readouterr().err
    assert "ScafResolveError:" in stderr and "file://" in stderr
    assert not destination.exists()
