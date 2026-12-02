from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from .candidate import (
    require_parent_config,
    require_parent_repository_root,
    resolve_child,
    resolve_compose_parent,
)
from .copier_compat import Copier81Compatibility
from .copier_questions import validate_questions
from .errors import ScafResolveError, ScafValidationError
from .git_client import GitClient
from .managed_paths import inspect_managed_path
from .manifest import ComposeManifest, load_manifest
from .reports import SourceSummary, ValidationReport, WorkingCopySummary
from .sources import (
    ResolutionWorkspace,
    ResolvedSource,
    is_remote,
    normalize_copier_git_locator,
)
from .version import __version__


def _local_path(locator: str, invocation_dir: Path) -> Path:
    return (invocation_dir / Path(locator).expanduser()).resolve(strict=True)


@contextmanager
def _validation_workspace() -> Iterator[ResolutionWorkspace]:
    with (
        TemporaryDirectory(prefix="scaf-validate-") as scratch,
        ResolutionWorkspace(Path(scratch)) as workspace,
    ):
        yield workspace


def _report(
    parent: WorkingCopySummary | SourceSummary,
    manifest: ComposeManifest,
    *,
    offline: bool = False,
) -> ValidationReport:
    children = tuple(spec.name for spec in manifest.dependencies)
    deferred = ["rendering and conflict detection (use scaf preview)"]
    deferred.extend(
        f"answers expressions for {spec.name}"
        for spec in manifest.dependencies
        if spec.answers
    )
    if offline:
        deferred.extend(f"child source and answer keys for {name}" for name in children)
    return ValidationReport(parent, children, tuple(sorted(deferred)))


def _validate_children(
    workspace: ResolutionWorkspace,
    parent: Path | ResolvedSource,
    manifest: ComposeManifest,
) -> None:
    for spec in manifest.dependencies:
        source = resolve_child(workspace, parent, spec)
        validate_questions(source, spec.answers, child_name=spec.name)


def _working_copy_summary(
    git: GitClient, root: Path, worktree: Path | None
) -> WorkingCopySummary:
    if worktree is None:
        return WorkingCopySummary(root, in_git=False)
    # Git metadata describes the report; it is not a validation prerequisite.
    # In particular, a newly initialized repository may not have a HEAD yet.
    head = dirty = None
    with suppress(ScafResolveError):
        head = git.head(worktree)
    with suppress(ScafResolveError, OSError):
        if git.is_sparse(worktree):
            # A full HEAD index would mistake sparse omissions for deletions.
            dirty = git.has_worktree_changes(worktree) or None
        else:
            dirty = not git.is_clean(worktree)
    return WorkingCopySummary(root, in_git=True, head=head, dirty=dirty)


def _validate_local_parent(
    locator: str, offline: bool, invocation_dir: Path
) -> ValidationReport:
    message = (
        f"--offline needs a local parent path, not {locator!r}."
        if offline
        else f"Validation needs a local parent directory, not {locator!r}."
    )
    try:
        root = _local_path(locator, invocation_dir)
        if not root.is_dir():
            raise ScafValidationError(message)
    except (OSError, RuntimeError, ValueError) as error:
        raise ScafValidationError(message) from error
    if inspect_managed_path(root, "scaf.yaml").kind != "regular":
        raise ScafValidationError(
            "A local Compose parent must have a regular scaf.yaml."
        )
    git = GitClient()
    worktree = git.worktree_root(root)
    require_parent_repository_root(root, worktree)
    manifest = load_manifest(root, __version__)
    require_parent_config(root)
    if not offline:
        with _validation_workspace() as workspace:
            workspace.enter_context(
                Copier81Compatibility.clone_directories(workspace.root)
            )
            # Non-Git parents retain config-only validation, without a tree walk.
            source_paths = git.worktree_paths(root) if worktree is not None else ()
            validate_questions(root, {}, source_paths=source_paths)
            _validate_children(workspace, root, manifest)
    return _report(
        _working_copy_summary(git, root, worktree), manifest, offline=offline
    )


def validate_parent(
    locator: str, offline: bool, invocation_dir: Path
) -> ValidationReport:
    normalized = normalize_copier_git_locator(locator)
    if not is_remote(normalized) and not locator.startswith("git+"):
        return _validate_local_parent(locator, offline, invocation_dir)
    if offline:
        raise ScafValidationError(
            f"--offline needs a local parent path, not {locator!r}."
        )

    repo = locator
    if not is_remote(normalized):
        # A git+ prefix explicitly opts into Git transport even for a path.
        try:
            root = _local_path(normalized, invocation_dir)
        except (OSError, RuntimeError, ValueError) as error:
            raise ScafResolveError(f"Cannot resolve {locator!r}: {error}") from error
        require_parent_repository_root(root, GitClient().worktree_root(root))
        repo = root.as_uri()
    with _validation_workspace() as workspace:
        parent = resolve_compose_parent(workspace, repo, None, invocation_dir).source
        manifest = load_manifest(parent.root, __version__)
        validate_questions(parent, {})
        _validate_children(workspace, parent, manifest)
        return _report(
            SourceSummary(
                locator, parent.requested_ref, parent.selected_ref, parent.commit
            ),
            manifest,
        )
