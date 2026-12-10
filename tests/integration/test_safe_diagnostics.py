import subprocess
import sys

import pytest
import yaml
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files

SENTINEL = "answer-value-do-not-disclose"
LOOKUP = "{{ {}[private].missing }}\n"


def scaf(cwd, *args):
    return subprocess.run(
        [sys.executable, "-m", "scaf_cli", *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )


def assert_safe_failure(result, error, *details):
    assert SENTINEL not in result.stdout + result.stderr
    assert result.returncode == 2, result.stderr
    assert f"{error}:" in result.stderr
    assert "Traceback" not in result.stderr
    assert all(detail in result.stderr for detail in details), result.stderr


@pytest.mark.usefixtures("isolate_git_config")
@pytest.mark.parametrize("command", ["create", "preview", "update"])
def test_parent_lookup_failure_never_discloses_answer(tmp_path, command):
    path = "template/output.jinja"
    parent = create_copier_template(
        tmp_path / "parent",
        {
            "_subdirectory": "template",
            "private": {"type": "str", "secret": True, "default": SENTINEL},
        },
        {"scaf.yaml": "{}\n", path: "safe\n" if command == "update" else LOOKUP},
    )
    if command == "update":
        created = scaf(tmp_path, "create", parent, "project", "--defaults")
        assert created.returncode == 0, created.stderr
        commit_files(parent, {path: LOOKUP}, "Add failing lookup")
        result = scaf(tmp_path / "project", "update")
        assert (tmp_path / "project/output").read_text() == "safe\n"
    else:
        dest = ["project"] if command == "create" else []
        result = scaf(tmp_path, command, parent, *dest, "--defaults")
        assert not (tmp_path / "project").exists()
    assert_safe_failure(result, "ScafTemplateError", path, "line 1", "UndefinedError")


@pytest.mark.usefixtures("isolate_git_config")
@pytest.mark.parametrize("boundary", ["render", "mapping"])
@pytest.mark.parametrize(
    ("expression", "diagnostic"),
    [
        ("section(private)", "Heading"),
        ("between(private, 'x')", "Marker"),
        ("lines_matching(private + '[')", "regular expression"),
    ],
)
def test_filter_failure_does_not_quote_values(
    tmp_path, boundary, expression, diagnostic
):
    value = "{{ 'safe' | " + expression + " }}"
    manifest = {}
    files = {"template/output.jinja": value if boundary == "render" else "safe\n"}
    if boundary == "mapping":
        child = create_copier_template(
            tmp_path / "child", {"selected": {"type": "str"}}, {"child.txt": "safe\n"}
        )
        manifest["dependencies"] = [
            {"name": "tool", "repo": str(child), "answers": {"selected": value}}
        ]
    files["scaf.yaml"] = yaml.safe_dump(manifest)
    parent = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template", "private": {"secret": True, "default": SENTINEL}},
        files,
    )
    if boundary == "mapping":
        result = scaf(tmp_path, "create", parent, "project", "--defaults")
        assert_safe_failure(
            result, "ScafAnswerError", "Child 'tool' answer 'selected'", diagnostic
        )
        assert not (tmp_path / "project").exists()
    else:
        assert_safe_failure(
            scaf(tmp_path, "preview", parent, "--defaults"),
            "ScafTemplateError",
            "template/output.jinja",
            diagnostic,
        )


@pytest.mark.usefixtures("isolate_git_config")
@pytest.mark.parametrize("boundary", ["render", "mapping"])
def test_child_lookup_failure_never_discloses_answer(tmp_path, boundary):
    child = create_copier_template(
        tmp_path / "child",
        {"private": {"type": "str", "secret": True}},
        {"output.jinja": LOOKUP if boundary == "render" else "safe\n"},
    )
    parent = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template", "private": {"secret": True, "default": SENTINEL}},
        {
            "scaf.yaml": yaml.safe_dump(
                {
                    "dependencies": [
                        {
                            "name": "child",
                            "repo": str(child),
                            "answers": {
                                "private": (
                                    "{{ private }}"
                                    if boundary == "render"
                                    else LOOKUP.strip()
                                )
                            },
                        }
                    ]
                }
            )
        },
    )
    result = scaf(tmp_path, "preview", parent, "--defaults")
    if boundary == "render":
        assert_safe_failure(
            result, "ScafTemplateError", "child", "output.jinja", "UndefinedError"
        )
    else:
        assert_safe_failure(
            result, "ScafAnswerError", "child", "private", "UndefinedError"
        )


@pytest.mark.usefixtures("isolate_git_config")
@pytest.mark.parametrize("role", ["parent", "child"])
def test_invalid_rendered_path_names_authored_path_not_answer(tmp_path, role):
    path = "{{ private }}.jinja"
    secret = {"private": {"type": "str", "secret": True, "default": f"../{SENTINEL}"}}
    config = {"_subdirectory": "template"}
    if role == "parent":
        path = f"template/{path}"
        config.update(secret)
        files = {"scaf.yaml": "{}\n", path: "output"}
    else:
        child = create_copier_template(tmp_path / "child", secret, {path: "output"})
        files = {
            "scaf.yaml": yaml.safe_dump(
                {"dependencies": [{"name": "child", "repo": str(child)}]}
            )
        }
    parent = create_copier_template(tmp_path / "parent", config, files)
    result = scaf(tmp_path, "create", parent, "project", "--defaults")
    assert_safe_failure(result, "ScafValidationError", path, "relative path")
    assert not (tmp_path / "project").exists()


@pytest.mark.usefixtures("isolate_git_config")
@pytest.mark.parametrize("role", ["parent", "child"])
@pytest.mark.parametrize("command", ["create", "preview"])
def test_recursive_copier_default_has_a_safe_answer_error(tmp_path, role, command):
    question = "items:\n  type: yaml\n  default: &a [1, *a]\n"
    parent_config = "_subdirectory: template\n"
    manifest = {}
    owner = "Parent"
    if role == "child":
        child = create_copier_template(
            tmp_path / "child", {}, {"copier.yaml": question}
        )
        manifest["dependencies"] = [{"name": "tool", "repo": str(child)}]
        owner = "Child 'tool'"
    else:
        parent_config += question
    parent = create_copier_template(
        tmp_path / "parent",
        {},
        {"copier.yaml": parent_config, "scaf.yaml": yaml.safe_dump(manifest)},
    )
    dest = ["project"] if command == "create" else []
    result = scaf(tmp_path, command, parent, *dest, "--defaults")
    assert_safe_failure(
        result,
        "ScafAnswerError",
        f"{owner} answer 'items'",
        "recursive or too deeply nested",
    )
    assert "[1," not in result.stdout + result.stderr
    assert not (tmp_path / "project").exists()


@pytest.mark.parametrize("legacy", [False, True], ids=["create", "legacy-create"])
def test_single_template_cast_failure_never_discloses_supplied_answer(tmp_path, legacy):
    parent = tmp_path / "single"
    parent.mkdir()
    (parent / "copier.yaml").write_text("count: {type: int, secret: true}\n")
    answers = tmp_path / "answers.yml"
    answers.write_text(f"count: {SENTINEL}\n")
    args = (
        ["project", "--answers-file", answers, parent]
        if legacy
        else ["create", parent, "project", "--answers-file", answers]
    )
    assert_safe_failure(
        scaf(tmp_path, *args, "--defaults") if not legacy else scaf(tmp_path, *args),
        "ScafAnswerError",
        "count",
        "int",
    )
    assert not (tmp_path / "project").exists()


def test_single_template_task_wrapper_does_not_repeat_rendered_arguments(tmp_path):
    parent = tmp_path / "single"
    parent.mkdir()
    (parent / "copier.yaml").write_text(
        yaml.safe_dump(
            {
                "private": {"default": SENTINEL, "secret": True},
                "_tasks": [
                    [sys.executable, "-c", "raise SystemExit(17)", "{{ private }}"]
                ],
            }
        )
    )

    result = scaf(tmp_path, "create", parent, "project", "--defaults")
    assert result.returncode == 2, result.stderr
    assert "Running task" in result.stderr  # Native Copier progress is unchanged.
    (diagnostic,) = (
        line
        for line in result.stderr.splitlines()
        if line.startswith("ScafTemplateError:")
    )
    assert SENTINEL not in diagnostic
    assert "exit status 17" in diagnostic and "Copier output" in diagnostic
    assert not (tmp_path / "project").exists()


def test_single_template_task_start_failure_does_not_disclose_executable(tmp_path):
    parent = tmp_path / "single"
    parent.mkdir()
    (parent / "copier.yaml").write_text(
        yaml.safe_dump(
            {
                "private": {"default": f"./{SENTINEL}", "secret": True},
                "_tasks": [[sys.executable, "-c", "pass"], ["{{ private }}"]],
            }
        )
    )

    result = scaf(tmp_path, "create", parent, "project", "--defaults")
    assert result.returncode == 2, result.stderr
    assert f"Running task 2 of 2: ['./{SENTINEL}']" in result.stderr
    (diagnostic,) = (
        line
        for line in result.stderr.splitlines()
        if line.startswith("ScafTemplateError:")
    )
    assert SENTINEL not in diagnostic
    assert "task 2" in diagnostic and "FileNotFoundError" in diagnostic
    assert not (tmp_path / "project").exists()


@pytest.mark.parametrize("filename", ["scaf.yaml", "copier.yaml"])
def test_offline_validate_omits_yaml_excerpt(tmp_path, filename):
    (tmp_path / "scaf.yaml").write_text("{}\n")
    (tmp_path / "copier.yaml").write_text("_subdirectory: template\n")
    (tmp_path / filename).write_text(f"answer: {SENTINEL}: invalid\n")
    assert_safe_failure(
        scaf(tmp_path, "validate", ".", "--offline"),
        "ScafValidationError",
        f"{filename}:1:",
        "ScannerError",
    )


def test_offline_validate_omits_the_offending_manifest_byte(tmp_path):
    (tmp_path / "scaf.yaml").write_bytes(b"answer: \xff\n")
    result = scaf(tmp_path, "validate", ".", "--offline")
    assert_safe_failure(
        result, "ScafValidationError", "scaf.yaml", "UnicodeDecodeError"
    )
    assert "0xff" not in result.stderr


@pytest.mark.usefixtures("isolate_git_config")
def test_online_validate_keeps_child_yaml_location_without_excerpt(tmp_path):
    child = create_copier_template(
        tmp_path / "child", {}, {"copier.yaml": f"answer: {SENTINEL}: invalid\n"}
    )
    parent = create_copier_template(
        tmp_path / "parent",
        {"_subdirectory": "template"},
        {
            "scaf.yaml": yaml.safe_dump(
                {"dependencies": [{"name": "child", "repo": str(child)}]}
            )
        },
    )
    assert_safe_failure(
        scaf(tmp_path, "validate", parent),
        "ScafValidationError",
        "copier.yaml:1:",
        "ScannerError",
    )


@pytest.mark.usefixtures("isolate_git_config")
@pytest.mark.parametrize("command", ["preview", "update", "create"])
def test_parent_task_with_undefined_value_only_blocks_create(tmp_path, command):
    task = ["echo", "{{ private }}", LOOKUP.strip()]
    config = {
        "_subdirectory": "template",
        "private": {"secret": True, "default": SENTINEL},
    }
    parent = create_copier_template(
        tmp_path / "parent", config, {"scaf.yaml": "{}\n", "template/file": "old"}
    )
    project = tmp_path / "project"
    if command == "update":
        created = scaf(tmp_path, "create", parent, project, "--defaults")
        assert created.returncode == 0, created.stderr
    commit_files(
        parent,
        {
            "copier.yaml": yaml.safe_dump({**config, "_tasks": [task]}),
            "template/file": "new",
        },
        "Add an unrenderable create task",
    )

    if command == "create":
        assert_safe_failure(
            scaf(tmp_path, "create", parent, project, "--defaults"),
            "ScafTemplateError",
            "Parent task 1",
            repr(tuple(task)),
            "UndefinedError",
        )
        assert not project.exists()
    elif command == "preview":
        result = scaf(tmp_path, "preview", parent, "--defaults")
        assert result.returncode == 0, result.stderr
        assert not project.exists()
    else:
        result = scaf(project, "update")
        assert result.returncode == 0, result.stderr
        assert (project / "file").read_text() == "new"


@pytest.mark.usefixtures("isolate_git_config")
@pytest.mark.parametrize("start", [False, True], ids=["nonzero-exit", "start-failure"])
def test_parent_task_failure_reports_authored_command_not_rendered_arguments(
    tmp_path, start
):
    command = (
        ["{{ private }}"]
        if start
        else [sys.executable, "-c", "raise SystemExit(17)", "{{ private }}"]
    )
    parent = create_copier_template(
        tmp_path / "parent",
        {
            "_subdirectory": "template",
            "private": {"secret": True, "default": SENTINEL},
            "_tasks": [command],
        },
        {"scaf.yaml": "{}\n", "template/file": "safe"},
    )
    detail = "FileNotFoundError" if start else "exit status 17"
    assert_safe_failure(
        scaf(tmp_path, "create", parent, "project", "--defaults"),
        "ScafTemplateError",
        "Parent task 1",
        repr(tuple(command)),
        detail,
    )
    assert not (tmp_path / "project").exists()
