from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml
from support.git_repositories import commit_files, init_repository

from scaf_cli.sources import ResolutionWorkspace


def create_copier_template(
    repository: Path,
    config: Mapping[str, object],
    files: Mapping[str, str] | None = None,
) -> Path:
    init_repository(repository)
    commit_files(
        repository,
        {"copier.yaml": yaml.safe_dump(dict(config), sort_keys=False), **(files or {})},
        "Add Copier template",
    )
    return repository


@pytest.fixture
def copier_template(tmp_path, isolate_git_config):
    with ResolutionWorkspace(tmp_path / "checkouts") as workspace:

        def resolve(config, files=None, *, name="template", ref=None):
            repo = create_copier_template(tmp_path / name, config, files)
            return workspace.resolve(str(repo), ref, tmp_path)

        yield resolve
