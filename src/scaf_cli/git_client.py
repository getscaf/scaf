import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory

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


# Git's synthetic origin/HEAD alias can overwrite a fetched branch named HEAD.
# Store advertised branch refs in a separate namespace during the same clone.
REMOTE_HEADS = "refs/scaf/heads"

_STATUS_ARGS = (
    "--no-optional-locks",
    "status",
    "--porcelain",
    "--ignore-submodules=none",
)


class GitClient:
    def __init__(self, scratch_root: Path | None = None):
        self._scratch_root = scratch_root

    def worktree_root(self, path: Path) -> Path | None:
        try:
            return Path(self._run(path, "rev-parse", "--show-toplevel"))
        except ScafResolveError:
            return None

    def is_repository(self, path: Path) -> bool:
        root = self.worktree_root(path)
        return root is not None and root == path.resolve()

    def is_bare_repository(self, path: Path) -> bool:
        try:
            return self._run(path, "rev-parse", "--is-bare-repository") == "true"
        except ScafResolveError:
            return False

    def is_bundle(self, path: Path) -> bool:
        if not path.is_file():
            return False
        try:
            self._run(None, "bundle", "list-heads", str(path))
        except ScafResolveError:
            return False
        return True

    def has_uncommitted_path(self, path: Path, relative: str) -> bool:
        pathspec = ("--", f":(literal){relative}")
        # Sparse processing can hide skip-worktree on a file that is present.
        index_output = self._run(
            path,
            "-c",
            "core.sparseCheckout=false",
            "-c",
            "index.sparse=false",
            "ls-files",
            "-v",
            "-z",
            *pathspec,
        )
        # Even a literal pathspec matches descendants if it names a directory.
        entries = [entry for entry in index_output.split("\0") if entry[2:] == relative]
        # -v uses S for skip-worktree and s when assume-unchanged is set too.
        if any(entry.startswith(("S ", "s ")) for entry in entries):
            raise ScafResolveError(
                f"Local Git parent {str(path)!r}: cannot determine the working-tree state of {relative}; "
                "clear its skip-worktree flag or use a cone-mode sparse checkout."
            )
        return bool(
            self._run(
                path,
                *_STATUS_ARGS,
                "--ignored",
                "--untracked-files=all",
                *pathspec,
            )
        ) or self._hidden_paths_dirty(path, entries, *pathspec)

    def worktree_paths(self, path: Path) -> tuple[str, ...]:
        """List tracked and unignored untracked paths relative to the given directory."""
        output = self._run(
            path, "ls-files", "-z", "--cached", "--others", "--exclude-standard"
        )
        return tuple(name for name in output.split("\0") if name)

    def is_sparse(self, path: Path) -> bool:
        return (
            self._run(
                path,
                "config",
                "--bool",
                "--default=false",
                "--get",
                "core.sparseCheckout",
            )
            == "true"
        )

    def has_worktree_changes(self, path: Path) -> bool:
        return bool(
            self._run(
                path,
                "-c",
                "core.fsmonitor=false",
                *_STATUS_ARGS,
                "--untracked-files=all",
            )
        )

    def is_clean(self, path: Path) -> bool:
        if self.has_worktree_changes(path):
            return False

        return not self._hidden_paths_dirty(path, self._index_entries(path))

    def _index_entries(self, path: Path, *pathspec: str) -> list[str]:
        return self._run(path, "ls-files", "-v", "-z", *pathspec).split("\0")

    def _hidden_paths_dirty(
        self, path: Path, entries: list[str], *pathspec: str
    ) -> bool:
        if not any(
            entry and (entry[0] == "S" or entry[0].islower()) for entry in entries
        ):
            return False

        # The original index may hide worktree changes.
        # Compare against a fresh HEAD index without its flags or stat cache.
        config = (
            "-c",
            "core.splitIndex=false",
            "-c",
            "core.sparseCheckout=false",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.ignoreStat=false",
        )
        with TemporaryDirectory(dir=self._scratch_root) as scratch:
            index = Path(scratch) / "index"
            self._run(path, *config, "read-tree", "HEAD", index=index)
            # Untracked files were covered before creating the scratch index.
            return bool(
                self._run(
                    path,
                    *config,
                    *_STATUS_ARGS,
                    "--untracked-files=no",
                    *pathspec,
                    index=index,
                )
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
            "--config",
            f"remote.origin.fetch=+refs/heads/*:{REMOTE_HEADS}/*",
            "--",
            locator,
            str(destination),
        )

    def checkout(self, path: Path, commit: str) -> None:
        self._run(path, "checkout", "--detach", commit, "--")

    def _run(self, path: Path | None, *args: str, index: Path | None = None) -> str:
        command = ["git", *args]
        where = f" in {str(path)!r}" if path is not None else ""
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in _REPOSITORY_ENV
        }
        env["LC_ALL"] = "C"
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        try:
            result = subprocess.run(  # nosec B603
                command,
                cwd=path,
                env=env,
                capture_output=True,
                check=True,
            )
        except subprocess.CalledProcessError as error:
            stderr = error.stderr.decode("utf-8", "surrogateescape").strip()
            raise ScafResolveError(f"{command!r}{where}: {stderr}") from error
        except (OSError, ValueError) as error:
            raise ScafResolveError(f"{command!r}{where}: {error}") from error
        return result.stdout.decode("utf-8", "surrogateescape").removesuffix("\n")
