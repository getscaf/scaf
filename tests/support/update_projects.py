import tempfile

import pytest
import yaml
from support.copier_templates import create_copier_template

from scaf_cli.cli import main


@pytest.fixture
def update_scratch(tmp_path, isolate_git_config, monkeypatch):
    root = tmp_path / "temporary"
    root.mkdir()
    monkeypatch.setenv("TMPDIR", str(root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    yield root
    assert not list(root.iterdir())


def make_parent(path, *, files=None, config=None, manifest=None):
    if files is None:
        files = {"parent.txt": "parent"}
    return create_copier_template(
        path,
        {"_subdirectory": "template", **(config or {})},
        {
            "scaf.yaml": yaml.safe_dump(manifest or {}),
            **{f"template/{name}": text for name, text in files.items()},
        },
    )


def create_project(parent, monkeypatch, *options):
    project = parent.parent / "my-project"
    assert main(["create", str(parent), str(project), "--defaults", *options]) == 0
    monkeypatch.chdir(project)
    return project


def fail_if_called(*args, **kwargs):
    pytest.fail("This operation must not be reached during update")
