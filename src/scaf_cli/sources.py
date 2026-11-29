import os
import re
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ContextManager, Literal, TypeVar

from packaging.version import InvalidVersion, Version

from .errors import ScafResolveError
from .git_client import REMOTE_HEADS, GitClient

VALID_REQUEST_KINDS = frozenset({"omitted", "branch", "tag", "commit"})

SelectorKind = Literal["omitted", "branch", "tag", "commit"]
T = TypeVar("T")


@dataclass(frozen=True)
class ResolvedSource:
    locator: str
    resolved_locator: str
    root: Path
    requested_ref: str | None
    selector_kind: SelectorKind
    selected_ref: str
    commit: str


@dataclass(frozen=True)
class LockedSource:
    # Children inherit a lock only on a repository match. For the parent,
    # whose locator is not a user-settable update option, leave this unset.
    repo: str | None
    requested_ref: str | None
    selector_kind: SelectorKind
    selected_ref: str
    commit: str


def normalize_copier_git_locator(locator: str) -> str:
    locator = locator.removeprefix("git+")
    for shortcut, host in (("gh:", "github.com"), ("gl:", "gitlab.com")):
        if locator.startswith(shortcut):
            repo = locator.removeprefix(shortcut).removeprefix("/")
            if not repo.endswith(".git"):
                repo += ".git"
            return f"https://{host}/{repo}"
    return locator


def release_tag_version(name: str) -> Version | None:
    try:
        parsed = Version(name)
    except InvalidVersion:
        return None
    return None if parsed.is_prerelease else parsed


def highest_release_tag(tags: Mapping[str, str]) -> str | None:
    releases = [
        (name, parsed)
        for name in sorted(tags)
        if (parsed := release_tag_version(name)) is not None
    ]
    ranked = sorted(releases, key=lambda item: item[1], reverse=True)
    return ranked[0][0] if ranked else None


def _is_remote(locator: str) -> bool:
    # Git accepts both URLs and scp-like host:path locators. A slash before
    # the first colon instead marks a local path, including ./name:with-colon.
    prefix, colon, _ = locator.partition(":")
    return bool(colon and "/" not in prefix)


def _repository_identity(locator: str) -> str:
    locator = normalize_copier_git_locator(locator)
    if not _is_remote(locator):
        # Local locks already hold canonical paths. Moving a checkout changes
        # its identity, even if it contains exactly the same Git history.
        return locator
    scheme, separator, address = locator.partition("://")
    if separator:
        authority, slash, path = address.partition("/")
        return scheme + separator + authority.rsplit("@", 1)[-1] + slash + path
    host, colon, path = locator.partition(":")
    return host.rsplit("@", 1)[-1] + colon + path


class ResolutionWorkspace:
    """Owns temporary source trees for the duration of the context."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self._stack = ExitStack()
        self._git = GitClient(scratch_root=self.root)

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)

    def enter_context(self, manager: ContextManager[T]) -> T:
        return self._stack.enter_context(manager)

    def resolve(
        self,
        locator: str,
        requested_ref: str | None,
        base: Path,
        require_clean: bool = True,
        *,
        allow_sparse: bool = False,
        locked: LockedSource | None = None,
    ) -> ResolvedSource:
        """Resolve against base, not cwd. For a child, pass the parent's original
        local repository root, not its temporary checkout. Dispatch canonicalizes
        relative CLI parent paths before passing them here. Only dispatch may
        allow sparse sources while it checks a commit for a Compose manifest.
        """
        resolved_locator = normalize_copier_git_locator(locator)
        remote = _is_remote(resolved_locator)
        try:
            if remote:
                path = self._clone(resolved_locator)
                head = None
            else:
                path = Path(resolved_locator)
                if resolved_locator.startswith("~"):
                    path = path.expanduser()
                if path.is_absolute():
                    path = path.resolve()
                    locator = str(path)
                else:
                    path = (base / path).resolve(strict=True)
                    normalized = os.path.normpath(resolved_locator)
                    # Preserve the local interpretation when this is re-resolved.
                    if _is_remote(normalized) or normalized.startswith(("git+", "~")):
                        normalized = "./" + normalized
                    try:
                        if (base / normalized).resolve(strict=True) == path:
                            locator = normalized
                    except (OSError, RuntimeError):
                        # Lexical normalization may discard a symlink before '..'.
                        pass
                resolved_locator = str(path)
                if not self._git.is_repository(path):
                    raise ScafResolveError(
                        "not a Git working tree root; use a file:// URL pointing "
                        "to a Git repository instead of a bare path or bundle"
                    )
                if not allow_sparse and self._git.is_sparse(path):
                    raise ScafResolveError(
                        "sparse checkouts are unsupported; use a full clone"
                    )
                head = self._git.head(path)
                if require_clean and not self._git.is_clean(path):
                    raise ScafResolveError("local Git working tree is dirty")

            if (
                locked is not None
                and locked.repo is not None
                and _repository_identity(locked.repo)
                != _repository_identity(resolved_locator)
            ):
                locked = None
            if locked is not None and not remote:
                # Verify locked tags and select their successors in one clone,
                # just as for remote sources, not against separate live refs.
                path = self._clone(resolved_locator)
            in_clone = remote or locked is not None
            kind, selected_ref, commit = self._select(
                path, requested_ref, None if in_clone else head, in_clone, locked=locked
            )
            if locked is not None:
                self._require_locked_selection(
                    locked, requested_ref, kind, selected_ref, commit
                )
            if not in_clone:
                path = self._clone(resolved_locator)
            self._git.checkout(path, commit)
        except (ScafResolveError, OSError, ValueError, RuntimeError) as error:
            raise ScafResolveError(
                f"Cannot resolve {resolved_locator!r} with ref {requested_ref!r}: {error}"
            ) from error
        return ResolvedSource(
            locator, resolved_locator, path, requested_ref, kind, selected_ref, commit
        )

    def verify_locked_tag(
        self, source: ResolvedSource, selected_ref: str, commit: str
    ) -> None:
        locator = source.resolved_locator
        path = source.root if _is_remote(locator) else Path(locator)
        try:
            self._verify_tag(
                path, self._git.list_refs(path, "refs/tags"), selected_ref, commit
            )
        except ScafResolveError as error:
            raise ScafResolveError(
                f"Cannot verify locked tag for {locator!r}: {error}"
            ) from error

    def _verify_tag(
        self, path: Path, tags: Mapping[str, str], selected_ref: str, commit: str
    ) -> None:
        if selected_ref not in tags:
            raise ScafResolveError(f"Locked tag {selected_ref!r} is missing")
        actual = self._git.resolve_commit(path, f"refs/tags/{selected_ref}")
        if actual != commit:
            raise ScafResolveError(
                f"Locked tag {selected_ref!r} moved from {commit} to {actual}"
            )

    @staticmethod
    def _require_locked_selection(
        locked: LockedSource,
        requested_ref: str | None,
        kind: SelectorKind,
        selected_ref: str,
        commit: str,
    ) -> None:
        if requested_ref == locked.requested_ref:
            if kind != locked.selector_kind:
                raise ScafResolveError(
                    f"Locked ref {requested_ref!r} no longer resolves as a {locked.selector_kind}"
                )
            if kind == "commit" and commit != locked.commit:
                raise ScafResolveError(
                    f"Locked commit selector {requested_ref!r} changed"
                )
        previous_is_tag = locked.selector_kind == "tag" or (
            locked.selector_kind == "omitted" and locked.selected_ref != "HEAD"
        )
        selected_is_tag = kind == "tag" or (
            kind == "omitted" and selected_ref != "HEAD"
        )
        if previous_is_tag and selected_is_tag and selected_ref == locked.selected_ref:
            if commit != locked.commit:
                raise ScafResolveError(
                    f"Locked tag {selected_ref!r} moved from {locked.commit} to {commit}"
                )

    def _clone(self, locator: str) -> Path:
        path = Path(self.enter_context(TemporaryDirectory(dir=self.root)))
        self._git.clone(locator, path)
        return path

    def _select(
        self,
        path: Path,
        ref: str | None,
        head: str | None,
        in_clone: bool,
        *,
        locked: LockedSource | None = None,
    ) -> tuple[SelectorKind, str, str]:
        if ref == "HEAD":
            return "branch", "HEAD", head or self._git.head(path)
        tags = self._git.list_refs(path, "refs/tags")
        if ref is None:
            if (
                locked is not None
                and locked.requested_ref is None
                and locked.selected_ref != "HEAD"
            ):
                self._verify_tag(path, tags, locked.selected_ref, locked.commit)
            else:
                locked = None
            tag = highest_release_tag(tags)
            if locked is not None and (
                tag is None or Version(tag) <= Version(locked.selected_ref)
            ):
                return "omitted", locked.selected_ref, locked.commit
            if tag is None:
                return "omitted", "HEAD", head or self._git.head(path)
            return "omitted", tag, self._git.resolve_commit(path, f"refs/tags/{tag}")

        branch_namespace = REMOTE_HEADS if in_clone else "refs/heads"
        branches = self._git.list_refs(path, branch_namespace)
        if ref.startswith("refs/heads/"):
            name = ref.removeprefix("refs/heads/")
            branch_match, tag_match = name in branches, False
        elif ref.startswith("refs/tags/"):
            name = ref.removeprefix("refs/tags/")
            branch_match, tag_match = False, name in tags
        else:
            name = ref
            branch_match, tag_match = name in branches, name in tags
        if branch_match and tag_match:
            raise ScafResolveError(
                f"Ambiguous ref {ref!r}; use refs/heads/{name} or refs/tags/{name}"
            )
        if branch_match:
            return "branch", name, branches[name]
        if tag_match:
            return "tag", name, self._git.resolve_commit(path, f"refs/tags/{name}")
        if re.fullmatch(r"[a-fA-F0-9]{4,64}", ref):
            commit = self._git.resolve_commit(path, ref)
            if commit.startswith(ref.lower()):
                return "commit", commit, commit
        raise ScafResolveError(f"No branch, tag or commit matches {ref!r}")
