import sys
import tempfile

import pytest
import yaml
from support.copier_templates import create_copier_template
from support.git_repositories import commit_files, create_tag, git

from scaf_cli.cli import main
from scaf_cli.preview import PreviewOptions, preview_parent

pytestmark = pytest.mark.filterwarnings(
    "ignore:GitWildMatchPattern .* is deprecated:DeprecationWarning:pathspec"
)


@pytest.fixture
def scratch(tmp_path, isolate_git_config, monkeypatch):
    root = tmp_path / "temporary"
    root.mkdir()
    monkeypatch.setenv("TMPDIR", str(root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    return root


def make_parent(root, manifest, config, files):
    return create_copier_template(
        root,
        {"_subdirectory": "template", **config},
        {"scaf.yaml": yaml.safe_dump(manifest, sort_keys=False), **files},
    )


def test_preview_reports_rendered_graph_with_conflicts_without_persisting(
    tmp_path, scratch, monkeypatch, capsys
):
    marker = tmp_path / "child-task-ran"
    zeta = create_copier_template(
        tmp_path / "zeta",
        {
            "label": {"type": "str"},
            "_jinja_extensions": ["jinja2.ext.do"],
            "_tasks": [
                [
                    sys.executable,
                    "-c",
                    f"from pathlib import Path; Path({str(marker)!r}).touch()",
                ]
            ],
        },
        {
            "README.md.jinja": "{% set v = [] %}{% do v.append(label) %}{{ v[0] }}",
            "z-last.txt": "child",
            "a-first.txt": "child",
            "hidden.txt": "excluded",
            "overlap.txt": "zeta",
            "join.txt": "join me",
        },
    )
    zeta_commit = git(zeta, "rev-parse", "HEAD")
    create_tag(zeta, "v1.0.0", zeta_commit)
    create_tag(
        zeta, "v2.0.0", commit_files(zeta, {"copier.yaml": "{}\n"}, "Drop label")
    )
    alpha = create_copier_template(
        tmp_path / "alpha", {}, {"overlap.txt": "alpha", "join.txt": "excluded"}
    )
    parent = make_parent(
        tmp_path / "parent",
        {
            "dependencies": [
                {
                    "name": "zeta",
                    "repo": "../zeta",
                    "ref": "refs/tags/v1.0.0",
                    "answers": {"label": "{{ label }}"},
                    "exclude": ["hidden.txt"],
                    "suppress": ["README.md"],
                    "context": ["README.md", "hidden.txt"],
                },
                {"name": "alpha", "repo": "../alpha", "exclude": ["join.txt"]},
            ],
            "compose": {
                "README.md": {"strategy": "render"},
                "join.txt": {"strategy": "concat", "sources": ["zeta", "alpha"]},
                "a-first.txt": {"strategy": "prefer", "source": "zeta"},
            },
        },
        {
            "label": "default-label",
            "token": {"type": "str", "secret": True},
            "_jinja_extensions": ["jinja2.ext.loopcontrols"],
            "suffix": "txt",
        },
        {
            "template/README.md.jinja": (
                "{% for item in [1, 2] %}{% break %}{% endfor %}"
                "{{ scaf.children.zeta.text['README.md'] }} {{ token }}"
            ),
            "template/{{ _folder_name if scaf.children.zeta.text['README.md'] == 'from-file' "
            "else missing_expected_label }}.{{ suffix }}.jinja": "parent output",
        },
    )
    parent_commit = git(parent, "rev-parse", "HEAD")
    create_tag(parent, "v1.0.0", parent_commit)
    create_tag(
        parent,
        "v2.0.0",
        commit_files(
            parent, {"scaf.yaml": "broken newest release\n"}, "Break manifest"
        ),
    )
    (tmp_path / "answers.yml").write_text(
        "label: from-file\ntoken: keep-this-private\n"
    )
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.iterdir())

    assert (
        main(
            [
                "preview",
                "./parent",
                "--vcs-ref",
                "v1.0.0",
                "--defaults",
                "--answers-file",
                "answers.yml",
            ]
        )
        == 0
    )
    output = capsys.readouterr()
    assert output.err == ""
    text = output.out
    assert "./parent" in text and "v1.0.0" in text and parent_commit in text
    assert (
        f"zeta: ../zeta — ref v1.0.0 (requested refs/tags/v1.0.0), commit {zeta_commit}"
        in text
    )
    assert (
        f"alpha: ../alpha — ref HEAD (default), commit {git(alpha, 'rev-parse', 'HEAD')}"
        in text
    )
    assert text.index("zeta: ../zeta") < text.index("alpha: ../alpha")
    assert "Excluded files:\n  zeta: hidden.txt\n  alpha: join.txt" in text
    assert "Suppressed files:\n  zeta: README.md\n  alpha: (none)" in text
    assert "Context files:\n  zeta: README.md\n  alpha: (none)" in text
    assert (
        "Pass-through files:\n  zeta: a-first.txt, join.txt, overlap.txt, z-last.txt"
        in text
    )
    assert (
        "Required compose paths:\n"
        "  README.md → render: parent\n"
        "  a-first.txt → prefer: zeta\n"
        "  join.txt → concat: zeta, alpha"
    ) in text
    assert "join.txt [validation] (alpha):" in text and "has excluded" in text
    assert (
        "overlap.txt [conflict] (zeta, alpha):" in text
        and "without a compose rule" in text
    )
    for count in ("child: 1", "parent: 1", "prefer: 1", "render: 1"):
        assert f"  {count}\n" in text
    assert "All final paths have exactly one owner." not in text
    assert "keep-this-private" not in text and "from-file" not in text
    assert str(scratch) not in text
    assert not marker.exists()
    assert set(tmp_path.iterdir()) == before

    report = preview_parent(
        PreviewOptions("./parent", "v1.0.0", tmp_path / "answers.yml", True), tmp_path
    )
    assert [
        (rule.path, rule.strategy, rule.sources) for rule in report.compose_rules
    ] == [
        ("README.md", "render", ("parent",)),
        ("join.txt", "concat", ("zeta", "alpha")),
        ("a-first.txt", "prefer", ("zeta",)),
    ]
    assert not marker.exists()
    assert not list(scratch.iterdir())


def test_preview_reports_clean_ownership_with_preview_folder_name(
    tmp_path, scratch, monkeypatch, capsys
):
    marker = tmp_path / "parent-task-ran"
    parent = make_parent(
        tmp_path / "parent",
        {"compose": {"scaf-preview.txt": {"strategy": "render"}}},
        {
            "_tasks": [
                [
                    sys.executable,
                    "-c",
                    f"from pathlib import Path; Path({str(marker)!r}).touch()",
                ]
            ]
        },
        {"template/{{ _folder_name }}.txt.jinja": "not reported"},
    )
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.iterdir())

    assert main(["preview", str(parent)]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert "scaf-preview.txt → render: parent" in output.out
    assert "All final paths have exactly one owner." in output.out
    assert "not reported" not in output.out
    assert not marker.exists()
    assert set(tmp_path.iterdir()) == before
    assert not list(tmp_path.rglob(".scaf"))
    assert not list(scratch.iterdir())


def test_preview_cleans_temporary_files_after_parent_render_failure(
    tmp_path, scratch, capsys
):
    parent = make_parent(
        tmp_path / "parent",
        {},
        {},
        {"template/file.jinja": "{{ missing }}"},
    )

    assert main(["preview", str(parent), "--defaults"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith("ScafTemplateError: ")
    assert "template/file.jinja" in output.err and "UndefinedError" in output.err
    assert "Traceback" not in output.err
    assert not list(scratch.iterdir())


def test_preview_requires_compose_without_loading_a_single_template(
    tmp_path, scratch, capsys
):
    parent = create_copier_template(
        tmp_path / "parent", {"_jinja_extensions": ["nonexistent.Extension"]}
    )

    assert main(["preview", str(parent)]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith("ScafValidationError: ") and "scaf.yaml" in output.err
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("command", ["preview", "create"])
@pytest.mark.parametrize(
    ("payload", "question", "diagnostic"),
    [
        (
            "token: @PRIVATE_SENTINEL\n",
            {"type": "int"},
            "answers.yml:1:8: invalid answers file (ScannerError)",
        ),
        (
            "token: !PRIVATE_SENTINEL ignored\n",
            {"type": "int"},
            "answers.yml:1:8: invalid answers file (ConstructorError)",
        ),
        (
            "token: PRIVATE_SENTINEL\n",
            {"type": "int"},
            "Parent answer 'token': invalid answer (expected int)",
        ),
        (
            "token: PRIVATE_SENTINEL\n",
            {"type": "str", "validator": "{{ dict()[token]() }}"},
            "Parent answer 'token': invalid answer (expected str)",
        ),
        (
            "token: PRIVATE_SENTINEL\n",
            {"type": "str", "validator": "{{ '  This token is blocked  ' }}"},
            "Parent answer 'token': invalid answer (expected str):   This token is blocked  ",
        ),
        (
            "token: !!bool PRIVATE_SENTINEL\n",
            {"type": "bool"},
            "answers.yml: invalid answers file (KeyError)",
        ),
        (
            "token: !<tag:PRIVATE_SENTINEL,%FF> text\n",
            {"type": "str"},
            "answers.yml:1:31: invalid answers file (ScannerError)",
        ),
        (
            "token: PRIVATE_SENTINEL\n",
            {"type": "str", "choices": ["{{ dict()[token]() }}"]},
            "Parent answer 'token': invalid answer (expected str)",
        ),
        (
            "token: PRIVATE_SENTINEL\n",
            {
                "type": "str",
                "choices": {
                    "Disabled": {
                        "value": "PRIVATE_SENTINEL",
                        "validator": "{{ 'Value is disabled by the template' }}",
                    },
                },
            },
            "Parent answer 'token': invalid answer (expected str): Value is disabled by the template",
        ),
    ],
)
def test_answer_errors_do_not_print_input(
    tmp_path, scratch, capsys, command, payload, question, diagnostic
):
    parent = make_parent(
        tmp_path / "parent", {}, {"token": {**question, "secret": True}}, {}
    )
    answers = tmp_path / "answers.yml"
    answers.write_text(payload)
    destination = tmp_path / "destination"
    args = [command, str(parent)]
    if command == "create":
        args.append(str(destination))

    assert main([*args, "--defaults", "--answers-file", str(answers)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("ScafAnswerError: ")
    assert "private_sentinel" not in captured.err.lower()
    assert captured.err.endswith(f"{diagnostic}\n")
    assert not destination.exists()
