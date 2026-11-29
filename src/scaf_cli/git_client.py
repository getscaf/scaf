import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from .errors import ScafResolveError

# Keep transport configuration, but do not let an inherited Git invocation
# redirect operations away from the explicit source or workspace checkout.
_REPOSITORY_ENV = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
}


class GitClient:
    def is_repository(self, path: Path) -> bool:
        try:
            root = self._run(path, "rev-parse", "--show-toplevel")
        except ScafResolveError:
            return False
        return Path(root) == path.resolve()

    def is_clean(self, path: Path) -> bool:
        return not self._run(
            path,
            "--no-optional-locks",
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )

    def head(self, path: Path) -> str:
        # Unlike rev-parse HEAD, an exact lookup cannot fall back to a tag
        # named HEAD when the repository's actual HEAD is unborn.
        oid = self._run(path, "show-ref", "--verify", "--hash", "HEAD")
        return self.resolve_commit(path, oid)

    def list_refs(self, path: Path, namespace: str) -> Mapping[str, str]:
        prefix = namespace.rstrip("/") + "/"
        refs = self._run(
            path, "for-each-ref", "--format=%(refname)%09%(objectname)", prefix
        )
        return {
            name.removeprefix(prefix): oid
            for line in refs.split("\n")
            if line
            for name, oid in [line.split("\t")]
        }

    def resolve_commit(self, path: Path, selector: str) -> str:
        return self._run(
            path, "rev-parse", "--verify", "--end-of-options", f"{selector}^{{commit}}"
        )

    def clone(self, locator: str, destination: Path) -> None:
        self._run(
            None,
            "clone",
            "--no-checkout",
            "--origin",
            "origin",
            "--",
            locator,
            str(destination),
        )

    def checkout(self, path: Path, commit: str) -> None:
        self._run(path, "checkout", "--detach", commit, "--")

    def _run(self, path: Path | None, *args: str) -> str:
        command = ["git", *args]
        where = f" in {str(path)!r}" if path is not None else ""
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in _REPOSITORY_ENV
        }
        env["LC_ALL"] = "C"
        try:
            result = subprocess.run(  # nosec B603
                command,
                cwd=path,
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="surrogateescape",
                check=True,
            )
        except subprocess.CalledProcessError as error:
            raise ScafResolveError(
                f"{command!r}{where}: {error.stderr.strip()}"
            ) from error
        except (OSError, ValueError) as error:
            raise ScafResolveError(f"{command!r}{where}: {error}") from error
        return result.stdout.removesuffix("\n")
