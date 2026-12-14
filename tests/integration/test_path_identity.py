import pytest
from support.copier_templates import create_copier_template
from support.update_projects import make_parent

from scaf_cli import copier_compat, copier_render
from scaf_cli.cli import main

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
    ),
    pytest.mark.usefixtures("isolate_git_config"),
]


def _create_error(capsys, source, destination):
    assert main(["create", str(source), str(destination), "--defaults"]) == 2
    error = capsys.readouterr().err
    assert "Traceback" not in error
    assert not destination.exists()
    return error


@pytest.mark.parametrize("template_role", ["parent", "child"])
@pytest.mark.parametrize(
    "spellings", [("FOO", "foo"), ("caf\u00e9.txt", "cafe\u0301.txt")]
)
def test_create_rejects_rendered_case_aliases_with_identical_bytes(
    tmp_path, monkeypatch, capsys, template_role, spellings
):
    config = dict(zip(("first", "second"), spellings))
    files = {"{{ first }}.jinja": "same", "{{ second }}.jinja": "same"}
    if template_role == "parent":
        source = make_parent(tmp_path / "parent", config=config, files=files)
    else:
        child = create_copier_template(tmp_path / "child", config, files)
        source = make_parent(
            tmp_path / "parent",
            manifest={"dependencies": [{"name": "child", "repo": str(child)}]},
        )

    inspect = copier_compat.inspect_managed_path

    def case_insensitive_inspect(root, path):
        if path in spellings:
            for spelling in spellings:
                facts = inspect(root, spelling)
                if facts.kind == "regular":
                    return facts
        return inspect(root, path)

    monkeypatch.setattr(copier_compat, "inspect_managed_path", case_insensitive_inspect)
    error = _create_error(capsys, source, tmp_path / "project")
    assert (
        "ScafConflictError: " in error
        and "Rendered paths collide ignoring case" in error
    )


@pytest.mark.parametrize("command", ["preview", "create"])
@pytest.mark.parametrize(
    "suppressed", [False, True], ids=["pass-through", "suppressed"]
)
def test_unicode_alias_between_parent_and_child_is_a_collision(
    tmp_path, capsys, command, suppressed
):
    composed, decomposed = "caf\u00e9.txt", "cafe\u0301.txt"
    child = create_copier_template(
        tmp_path / "child", {"filename": decomposed}, {"{{ filename }}.jinja": "same"}
    )
    source = make_parent(
        tmp_path / "parent",
        config={"filename": composed},
        files={"{{ filename }}.jinja": "same"},
        manifest={
            "dependencies": [
                {
                    "name": "child",
                    "repo": str(child),
                    "suppress": [decomposed] if suppressed else [],
                }
            ]
        },
    )
    destination = tmp_path / "project"
    if command == "preview":
        assert main(["preview", str(source), "--defaults"]) == 0
        report = capsys.readouterr().out
        assert "Unresolved conflicts:" in report
        assert "collide ignoring case" in report
        assert composed in report and decomposed in report
        assert not destination.exists()
    else:
        error = _create_error(capsys, source, destination)
        assert "ScafConflictError: " in error and "collide ignoring case" in error


@pytest.mark.parametrize("template_role", ["parent", "child"])
def test_create_rejects_answer_artifact_alias(
    tmp_path, monkeypatch, capsys, template_role
):
    artifact, alias = ".copier-answers.yml", ".COPIER-ANSWERS.YML"
    if template_role == "parent":
        source = make_parent(tmp_path / "parent", files={alias: "template output"})
    else:
        child = create_copier_template(
            tmp_path / "child", {}, {alias: "template output"}
        )
        source = make_parent(
            tmp_path / "parent",
            manifest={"dependencies": [{"name": "child", "repo": str(child)}]},
        )

    inspect = copier_render.inspect_managed_path

    def case_insensitive_inspect(root, path):
        entry = inspect(root, path)
        if path == artifact and entry.kind == "missing":
            return inspect(root, alias)
        return entry

    monkeypatch.setattr(copier_render, "inspect_managed_path", case_insensitive_inspect)
    error = _create_error(capsys, source, tmp_path / "project")
    assert "reserved answer artifact" in error and alias in error and artifact in error
