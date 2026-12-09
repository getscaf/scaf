from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml
from copier import template
from support.git_repositories import commit_files, init_repository

from scaf_cli import copier_compat
from scaf_cli.candidate import ResolvedParent, require_parent_config
from scaf_cli.copier_questions import child_questions, parent_questions
from scaf_cli.sources import ResolutionWorkspace, ResolvedSource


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


@pytest.fixture
def copier_parent_template(copier_template):
    def resolve(config, files=None, *, name="parent"):
        source = copier_template(
            {"_subdirectory": "template", **config},
            {"scaf.yaml": "dependencies: []", **(files or {})},
            name=name,
        )
        return ResolvedParent(source, require_parent_config(source.root))

    return resolve


def collect_parent_answers(
    parent: ResolvedParent,
    supplied: Mapping[str, object],
    defaults: bool,
    interactive: bool,
    ignore_removed: bool,
    *,
    require_secret_defaults: bool = False,
) -> Mapping[str, object]:
    with parent_questions(
        parent.source,
        supplied,
        defaults,
        interactive,
        ignore_removed,
        declarations=parent.config,
        require_secret_defaults=require_secret_defaults,
    ) as questions:
        return questions.answers


def resolve_child_answers(
    child_name: str, source: ResolvedSource, supplied: Mapping[str, object]
) -> Mapping[str, object]:
    with child_questions(child_name, source, supplied) as questions:
        return questions.answers


@pytest.fixture
def copier_config_loads(monkeypatch):
    loads = []
    load_config = template.load_template_config

    def record_load(path, *args, **kwargs):
        loads.append(path)
        return load_config(path, *args, **kwargs)

    # Scaf holds an alias to the underlying Copier parser for its confined loader.
    monkeypatch.setattr(copier_compat, "load_template_config", record_load)
    monkeypatch.setattr(template, "load_template_config", record_load)
    return loads
