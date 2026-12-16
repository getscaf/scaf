import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from plumbum import local


@pytest.fixture
def isolate_git_config(monkeypatch):
    settings = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
    }
    for key in os.environ:
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    for key, value in settings.items():
        monkeypatch.setenv(key, value)

    # Copier uses Plumbum's process environment snapshot for its Git commands.
    with local.env():
        for key in tuple(local.env.keys()):
            if key.startswith("GIT_"):
                local.env.pop(key)
        local.env.update(settings)
        yield


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def init_repository(repo: Path) -> Path:
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    git(repo, "config", "user.name", "Scaf Tests")
    git(repo, "config", "user.email", "scaf-tests@example.invalid")
    return repo


def commit_files(repo: Path, files: Mapping[str, str], message: str) -> str:
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def create_tag(repo: Path, name: str, commit: str, *, annotated: bool = False) -> None:
    options = ("-a", "-m", name) if annotated else ()
    git(repo, "tag", *options, name, commit)


def create_branch(repo: Path, name: str, commit: str) -> None:
    git(repo, "branch", name, commit)
