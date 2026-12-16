import os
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


@pytest.mark.parametrize("compose", [False, True], ids=["fallback", "compose"])
def test_absolute_config_include_uses_native_copier_only_for_fallback(
    tmp_path, isolate_git_config, capsys, compose
):
    included = tmp_path / "external.yml"
    included.write_text("_subdirectory: template\nlabel: included\n")
    source = tmp_path / "source"
    config = f"!include {included}\n"
    files = {"copier.yaml": config, "template/value.jinja": "{{ label }}"}
    destination = tmp_path / "scaf-output"
    if compose:
        create_copier_template(source, {}, {**files, "scaf.yaml": "{}\n"})
        assert create(source, destination, "--defaults") == 2
        assert "Invalid !include" in capsys.readouterr().err
        assert not destination.exists()
    else:
        (source / "template").mkdir(parents=True)
        for path, text in files.items():
            (source / path).write_text(text)
        native = tmp_path / "native-output"
        copier.run_copy(str(source), native, defaults=True, quiet=True)
        assert (native / "value").read_text() == "included"
        assert create(source, destination, "--defaults") == 0
        assert (destination / "value").read_bytes() == (native / "value").read_bytes()


@pytest.mark.parametrize(
    ("config", "supplied", "rendered"),
    [
        (
            "type: yaml\n"
            "  validator: '{% if enabled is not boolean %}Expected a boolean{% endif %}'\n",
            '"true"',
            "true",
        ),
        ("type: json\n", '"not raw JSON"', "not raw JSON"),
    ],
    ids=["quoted-yaml-boolean", "json-string"],
)
def test_single_template_validates_cast_supplied_answers(
    tmp_path, config, supplied, rendered
):
    source = tmp_path / "template"
    source.mkdir()
    (source / "copier.yaml").write_text(f"enabled:\n  {config}")
    (source / "value.jinja").write_text("{{ enabled }}")
    answers = tmp_path / "answers.yml"
    answers.write_text(f"enabled: '{supplied}'\n")
    destination = tmp_path / "output"

    assert (
        create(source, destination, "--defaults", "--answers-file", str(answers)) == 0
    )
    assert (destination / "value").read_text() == rendered


@pytest.mark.parametrize(
    ("supplied", "message"),
    [
        ('"true"', None),
        ("true", "Boolean choice is disabled"),
        ("blocked", "  Blocked by question validator  "),
    ],
    ids=["disabled-on-reparse", "disabled-on-initial-parse", "question-validator"],
)
def test_single_template_choice_validation(tmp_path, capsys, supplied, message):
    source = tmp_path / "template"
    source.mkdir()
    (source / "copier.yaml").write_text(
        """enabled:
  type: yaml
  choices:
    Boolean: {value: true, validator: Boolean choice is disabled}
    String: {value: '"true"'}
    Blocked: {value: blocked}
  validator: "{% if enabled == 'blocked' %}  Blocked by question validator  {% endif %}"
"""
    )
    (source / "value.jinja").write_text("{{ enabled | tojson }}")
    answers = tmp_path / "answers.yml"
    answers.write_text(f"enabled: '{supplied}'\n")
    destination = tmp_path / "output"

    if message is None:
        native = tmp_path / "native"
        copier.run_copy(
            str(source), native, data={"enabled": supplied}, defaults=True, quiet=True
        )
        assert (native / "value").read_text() == '"true"'
        assert (
            create(source, destination, "--defaults", "--answers-file", str(answers))
            == 0
        )
        assert (destination / "value").read_text() == '"true"'
    else:
        assert (
            create(source, destination, "--defaults", "--answers-file", str(answers))
            == 2
        )
        assert capsys.readouterr().err == (
            "ScafAnswerError: Template answer 'enabled': "
            f"invalid answer (expected yaml): {message}\n"
        )
        assert not destination.exists()


@pytest.fixture
def copier_scratch(tmp_path, monkeypatch, isolate_git_config):
    scratch = tmp_path / "temporary"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", None)
    # Copier's synthetic dirty-HEAD commit uses Plumbum's environment.
    with local.env(
        GIT_AUTHOR_NAME="Scaf Tests",
        GIT_AUTHOR_EMAIL="scaf-tests@example.invalid",
        GIT_COMMITTER_NAME="Scaf Tests",
        GIT_COMMITTER_EMAIL="scaf-tests@example.invalid",
    ):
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
    from scaf_cli import create as create_module

    resolve_dispatch = create_module.resolve_dispatch

    def move_branch(*args, **kwargs):
        dispatch = resolve_dispatch(*args, **kwargs)
        git(source, "branch", "-f", "moving", "main")
        return dispatch

    monkeypatch.setattr(create_module, "resolve_dispatch", move_branch)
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

        monkeypatch.setattr("scaf_cli.copier_compat.unsafe_prompt", interrupt)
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


@pytest.mark.parametrize("kind", ["bare", "bundle"])
def test_local_git_archive_fallback_uses_requested_commit(
    tmp_path, isolate_git_config, capsys, kind
):
    source = create_copier_template(tmp_path / "template", {}, {"value": "committed"})
    git(source, "switch", "-c", "compose")
    commit_files(
        source,
        {"scaf.yaml": "{}\n", "copier.yaml": "_subdirectory: template\n"},
        "Add Compose on the default branch only",
    )
    if kind == "bare":
        archive = tmp_path / "template.git"
        git(tmp_path, "clone", "--bare", str(source), str(archive))
    else:
        archive = tmp_path / "template.bundle"
        git(source, "bundle", "create", str(archive), "--all")

    destination = tmp_path / "output"
    assert create(archive, destination, "--defaults", "--vcs-ref", "main") == 0
    assert (destination / "value").read_text() == "committed"
    assert not (destination / ".scaf").exists()
    capsys.readouterr()

    composed = tmp_path / "composed"
    assert create(archive, composed, "--defaults", "--vcs-ref", "compose") == 2
    assert (
        "is not a working directory; use a file:// URL for a bare Git repository or bundle."
        in capsys.readouterr().err
    )
    assert not composed.exists()


@pytest.mark.parametrize("signal_error", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("replaced", [False, True])
def test_interrupt_after_first_write_cleans_only_owned_destination(
    tmp_path, monkeypatch, capsys, signal_error, replaced
):
    source = tmp_path / "template"
    source.mkdir()
    (source / "value").write_text("partial")
    destination = tmp_path / "output"
    moved = tmp_path / "moved"
    render_file = copier.Worker._render_file

    def interrupt(worker, path):
        render_file(worker, path)
        assert (destination / "value").read_text() == "partial"
        if replaced:
            destination.rename(moved)
            destination.mkdir()
            (destination / "external").write_text("leave intact")
        raise signal_error

    monkeypatch.setattr(copier.Worker, "_render_file", interrupt)
    assert create(source, destination, "--defaults") == 2
    stderr = capsys.readouterr().err
    assert "ScafTemplateError: Execution stopped by user" in stderr
    assert "Traceback" not in stderr
    if replaced:
        assert (destination / "external").read_text() == "leave intact"
    else:
        assert not destination.exists()


def test_destination_claim_does_not_overwrite_a_directory_created_while_prompting(
    tmp_path, monkeypatch, capsys
):
    source = tmp_path / "template"
    source.mkdir()
    (source / "copier.yaml").write_text("label: default\n")
    (source / "value").write_text("template output")
    destination = tmp_path / "output"

    def answer(*args, **kwargs):
        destination.mkdir()
        (destination / "external").write_text("leave intact")
        return {"label": "answered"}

    monkeypatch.setattr("scaf_cli.copier_compat.unsafe_prompt", answer)
    assert create(source, destination) == 2
    assert "already exists" in capsys.readouterr().err
    assert {p.name for p in destination.iterdir()} == {"external"}


@pytest.mark.parametrize("ref", ["v1.0.0", "release"])
def test_sparse_single_template_renders_the_full_selected_commit(
    tmp_path, isolate_git_config, ref
):
    source = create_copier_template(
        tmp_path / "template", {}, {"kept/file": "included", "other/file": "selected"}
    )
    git(source, "tag", "v1.0.0")
    git(source, "branch", "release")
    commit_files(source, {"other/file": "new HEAD"}, "Change HEAD")
    git(source, "sparse-checkout", "set", "--cone", "kept")
    assert not (source / "other/file").exists()
    destination = tmp_path / "output"
    assert create(source, destination, "--defaults", "--vcs-ref", ref) == 0
    assert (destination / "other/file").read_text() == "selected"


def test_sparse_manifest_named_directory_does_not_block_single_tag(
    tmp_path, isolate_git_config
):
    source = create_copier_template(tmp_path / "template", {}, {"kept/file": "single"})
    git(source, "tag", "v1.0.0")
    commit_files(source, {"scaf.yaml/fixture": "not a manifest"}, "Add fixture only")
    git(source, "sparse-checkout", "set", "--cone", "kept")
    assert not (source / "scaf.yaml").exists()
    assert git(source, "ls-files", "-v", "--", "scaf.yaml") == "S scaf.yaml/fixture"
    assert not git(source, "status", "--porcelain")

    destination = tmp_path / "output"
    assert create(source, destination, "--defaults", "--vcs-ref", "v1.0.0") == 0
    assert (destination / "kept/file").read_text() == "single"
    assert not (destination / ".scaf").exists()


def test_sparse_omission_has_undetermined_manifest_state_at_single_tag(
    tmp_path, isolate_git_config, capsys
):
    source = create_copier_template(tmp_path / "template", {}, {"kept/file": "single"})
    git(source, "tag", "v1.0.0")
    commit_files(source, {"scaf.yaml": "dependencies: []\n"}, "Add manifest")
    git(source, "sparse-checkout", "set", "--no-cone", "/kept/")
    assert not (source / "scaf.yaml").exists()
    assert not git(source, "status", "--porcelain")
    destination = tmp_path / "output"
    assert create(source, destination, "--defaults", "--vcs-ref", "v1.0.0") == 2
    stderr = capsys.readouterr().err
    assert "ScafResolveError:" in stderr and "cannot determine" in stderr
    assert "cone-mode" in stderr and "skip-worktree" in stderr
    assert not destination.exists()


def test_native_skip_if_exists_does_not_skip_new_output(tmp_path):
    source = tmp_path / "template"
    source.mkdir()
    (source / "copier.yaml").write_text("_skip_if_exists: [value]\n")
    (source / "value").write_text("new")
    destination = tmp_path / "output"
    assert create(source, destination) == 0
    assert (destination / "value").read_text() == "new"


@pytest.mark.parametrize(
    "tasks, location",
    [
        ({"cmd": "echo"}, "_tasks"),
        ([[]], "_tasks[0]"),
        ([{"cmd": "echo"}], "_tasks[0]"),
        ([["echo", 123]], "_tasks[0]"),
    ],
)
def test_malformed_fallback_tasks_are_template_errors(
    tmp_path, capsys, tasks, location
):
    import yaml

    source = tmp_path / "template"
    source.mkdir()
    (source / "copier.yaml").write_text(yaml.safe_dump({"_tasks": tasks}))
    (source / "value").write_text("should not render")
    destination = tmp_path / "output"
    assert create(source, destination, "--defaults") == 2
    stderr = capsys.readouterr().err
    assert "ScafTemplateError: " in stderr
    assert location in stderr
    assert "Traceback" not in stderr
    assert not destination.exists()


@pytest.mark.parametrize(
    "file_value, injected, matches",
    [
        ([[True]], [[1]], False),
        ({"nested": [1]}, {"nested": [1.0]}, False),
        ({True: "v"}, {1: "v"}, False),
        ({"nested": [1]}, {"nested": [1]}, True),
    ],
)
def test_answer_merge_compares_nested_value_types(
    tmp_path, file_value, injected, matches
):
    import yaml

    from scaf_cli.create import load_create_answers
    from scaf_cli.errors import ScafAnswerError

    path = tmp_path / "answers.yml"
    path.write_text(yaml.safe_dump({"value": file_value}))
    if matches:
        assert load_create_answers(path, {"value": injected}) == {"value": injected}
    else:
        with pytest.raises(ScafAnswerError, match="'value' differs"):
            load_create_answers(path, {"value": injected})


@pytest.mark.parametrize("ref", ["HEAD", "v1.0.0"])
@pytest.mark.parametrize("delete_manifest", [False, True], ids=["present", "deleted"])
def test_manifest_flagged_skip_worktree_fails_closed_in_cone_mode(
    tmp_path, isolate_git_config, capsys, ref, delete_manifest
):
    source = create_copier_template(tmp_path / "template", {}, {"kept/file": "single"})
    git(source, "tag", "v1.0.0")
    commit_files(source, {"scaf.yaml": "dependencies: []\n"}, "Add manifest")
    git(source, "sparse-checkout", "set", "--cone", "kept")
    assert (source / "scaf.yaml").is_file()
    git(source, "update-index", "--skip-worktree", "scaf.yaml")
    if delete_manifest:
        (source / "scaf.yaml").unlink()
    assert (source / "scaf.yaml").exists() is (not delete_manifest)
    destination = tmp_path / "output"
    assert create(source, destination, "--defaults", "--vcs-ref", ref) == 2
    stderr = capsys.readouterr().err
    assert "ScafResolveError:" in stderr and "cannot determine" in stderr
    assert "scaf.yaml" in stderr and "skip-worktree" in stderr
    assert not destination.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
def test_interrupt_cleans_claimed_destination_with_no_permissions(
    tmp_path, monkeypatch, capsys
):
    source = tmp_path / "template"
    source.mkdir()
    (source / "value").write_text("partial")
    destination = tmp_path / "output"
    render_file = copier.Worker._render_file

    def interrupt(worker, path):
        render_file(worker, path)
        assert (destination / "value").read_text() == "partial"
        destination.chmod(0)
        raise KeyboardInterrupt

    monkeypatch.setattr(copier.Worker, "_render_file", interrupt)
    try:
        assert create(source, destination, "--defaults") == 2
        assert "ScafTemplateError: Execution stopped by user" in capsys.readouterr().err
        assert not destination.exists()
    finally:
        if destination.exists():
            destination.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
def test_failed_claim_with_unreadable_umask_leaves_no_destination(
    tmp_path, monkeypatch, capsys
):
    source = tmp_path / "template"
    source.mkdir()
    (source / "value").write_text("file")
    destination = tmp_path / "output"
    collect = Copier81Compatibility.collect_answers
    masks = []

    def ask_with_umask(adapter, worker, **kwargs):
        answers = collect(adapter, worker, **kwargs)
        # Apply the mask at the claim boundary, not to Copier's Git probes.
        masks.append(os.umask(0o422))
        return answers

    monkeypatch.setattr(Copier81Compatibility, "collect_answers", ask_with_umask)
    try:
        assert create(source, destination, "--defaults") == 2
        stderr = capsys.readouterr().err
        assert "ScafTemplateError:" in stderr and "Permission denied" in stderr
        assert "Traceback" not in stderr
        assert not destination.exists()
    finally:
        if masks:
            os.umask(masks[0])
        if destination.exists():
            destination.chmod(0o700)


@pytest.mark.parametrize(
    "yaml_value, injected",
    [("!!set {true}", {1}), ("!!pairs [{name: [true]}]", [("name", [1])])],
)
def test_non_json_answers_conflict_only_when_their_keys_collide(
    tmp_path, yaml_value, injected
):
    from scaf_cli.create import load_create_answers
    from scaf_cli.errors import ScafAnswerError

    path = tmp_path / "answers.yml"
    path.write_text(f"value: {yaml_value}\n")
    assert type(load_create_answers(path, {})["value"]) is type(injected)
    assert load_create_answers(None, {"value": injected})["value"] is injected
    with pytest.raises(ScafAnswerError, match="'value' differs"):
        load_create_answers(path, {"value": injected})


def test_failed_descriptor_check_rolls_back_empty_copy_destination(
    tmp_path, monkeypatch, capsys
):
    import errno
    import fcntl

    source = tmp_path / "template"
    source.mkdir()
    (source / "value").write_text("file")
    destination = tmp_path / "output"
    fstat = os.fstat

    def fail_on_read_descriptor(fd):
        result = fstat(fd)
        if (
            destination.exists()
            and os.path.samestat(result, destination.lstat())
            and not (fcntl.fcntl(fd, fcntl.F_GETFL) & getattr(os, "O_PATH", 0))
        ):
            raise OSError(errno.EIO, "cannot inspect read descriptor")
        return result

    monkeypatch.setattr(os, "fstat", fail_on_read_descriptor)
    assert create(source, destination, "--defaults") == 2
    stderr = capsys.readouterr().err
    assert "ScafTemplateError:" in stderr and "cannot inspect read descriptor" in stderr
    assert not destination.exists()
