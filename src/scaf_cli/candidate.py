from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from copier import Worker

from .answers import evaluate_answer_mapping, mapped_secret_questions, storable_answers
from .composition import compose_files
from .copier_compat import Copier81Compatibility
from .copier_questions import child_questions, parent_questions
from .copier_render import ChildRender, ParentRender, render_child, render_parent
from .errors import ScafResolveError, ScafValidationError
from .git_client import GitClient
from .inventory import FileRecord
from .managed_paths import inspect_managed_path
from .manifest import ComposeManifest, DependencySpec, RenderRule, load_manifest
from .ownership import OwnershipAnalysis, analyze_ownership, require_ownership_map
from .parent_context import build_parent_context
from .sources import (
    LockedSource,
    ResolutionWorkspace,
    ResolvedSource,
    highest_release_tag,
    is_remote,
    normalize_copier_git_locator,
)
from .state_files import ProjectState, build_project_state
from .version import __version__


@dataclass(frozen=True)
class AnswerInputs:
    values: Mapping[str, object]
    defaults: bool
    interactive: bool
    ignore_removed: bool
    stored: bool = False
    require_secret_defaults: bool = False


@dataclass(frozen=True)
class FallbackRequest:
    destination: Path
    data: Mapping[str, object]
    defaults: bool

    def worker(self, locator: str, ref: str | None) -> Worker:
        return Worker(
            src_path=locator,
            vcs_ref=ref,
            dst_path=self.destination,
            data=dict(self.data),
            defaults=self.defaults,
            unsafe=True,
        )


@dataclass(frozen=True)
class ParentLocator:
    raw: str
    local_path: str | None

    @classmethod
    def parse(cls, repo: str) -> "ParentLocator":
        normalized = normalize_copier_git_locator(repo)
        return cls(repo, None if is_remote(normalized) else normalized)

    @property
    def working_copy_path(self) -> str | None:
        return None if self.raw.startswith("git+") else self.local_path

    def resolve_git_source(
        self,
        workspace: ResolutionWorkspace,
        git: GitClient,
        ref: str | None,
        base: Path,
        *,
        locked: LockedSource | None = None,
    ) -> ResolvedSource:
        if self.local_path is None:
            return workspace.resolve(self.raw, ref, base, locked=locked)
        # An explicit git+ path uses Git transport, not the working copy.
        root = local_parent_path(self.local_path, base)
        require_parent_repository_root(root, git.worktree_root(root))
        source = workspace.resolve(root.as_uri(), ref, base, locked=locked)
        return replace(source, locator=f"git+{root}")


@dataclass(frozen=True)
class SingleTemplate:
    locator: str
    ref: str | None = None


@dataclass(frozen=True)
class ResolvedParent:
    """A pinned Compose source and its statically validated Copier declarations."""

    source: ResolvedSource
    config: Mapping[str, object]


DispatchResult = ResolvedParent | SingleTemplate | Worker


@dataclass(frozen=True)
class CandidateRequest:
    workspace: ResolutionWorkspace
    parent: ResolvedParent
    answers: AnswerInputs
    folder_name: str
    finalize_tasks: bool = False


@dataclass(frozen=True)
class CompositionAnalysis:
    parent: ResolvedSource
    manifest: ComposeManifest
    parent_answers: Mapping[str, object]
    children: tuple[ChildRender, ...]
    parent_render: ParentRender
    classifications: Mapping[str, Mapping[str, tuple[str, ...]]]
    ownership: OwnershipAnalysis
    storable_answers: Mapping[str, Mapping[str, object]]


@dataclass(frozen=True)
class ComposeCandidate:
    analysis: CompositionAnalysis
    files: Mapping[str, FileRecord]
    state: ProjectState


def require_parent_config(root: Path) -> Mapping[str, object]:
    config = inspect_managed_path(root, "copier.yaml")
    if config.kind != "regular":
        raise ScafValidationError("A Compose parent must have a root copier.yaml file.")
    declarations = Copier81Compatibility.parent_config(config.path)
    if declarations.get("_subdirectory") != "template":
        raise ScafValidationError(
            "Set _subdirectory: template in the parent copier.yaml."
        )
    return declarations


def require_parent_repository_root(root: Path, worktree: Path | None) -> None:
    if worktree is not None and worktree != root:
        raise ScafResolveError(
            f"Compose parent must be the root of its Git repository (inside {worktree})"
        )


def _has_manifest(root: Path) -> bool:
    return inspect_managed_path(root, "scaf.yaml").kind != "missing"


def local_parent_path(locator: str, invocation_dir: Path) -> Path:
    try:
        return (invocation_dir / Path(locator).expanduser()).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise ScafResolveError(
            f"Cannot resolve local template {locator!r}: {error}"
        ) from error


def _copier_git_locator(locator: str) -> str:
    # Copier 8.1's own locator inference does not recognize all Git transports
    # (e.g. file:// URLs with no .git suffix) or linked Git worktrees.
    if is_remote(locator) or not (Path(locator) / ".git").is_dir():
        return f"git+{locator}"
    return locator


def _contain_copier_clones(workspace: ResolutionWorkspace) -> None:
    workspace.enter_context(Copier81Compatibility.clone_directories(workspace.root))


def _require_committed_manifest(git: GitClient, root: Path) -> None:
    if git.has_uncommitted_path(root, "scaf.yaml"):
        raise ScafResolveError(
            f"Local Git parent {str(root)!r} is dirty: commit scaf.yaml first."
        )


def _resolved_compose_parent(
    source: ResolvedSource, manifest_kind: str
) -> ResolvedParent:
    if manifest_kind == "missing":
        raise ScafValidationError("A Compose parent with a root scaf.yaml is required.")
    if manifest_kind != "regular":
        raise ScafValidationError(
            "A Compose parent's scaf.yaml must be a regular file."
        )
    return ResolvedParent(source, require_parent_config(source.root))


def resolve_compose_parent(
    workspace: ResolutionWorkspace,
    locator: ParentLocator,
    ref: str | None,
    base: Path,
    *,
    locked: LockedSource | None = None,
) -> ResolvedParent:
    """Resolve a Compose-only parent without preparing a single-template copy."""
    _contain_copier_clones(workspace)
    git = GitClient(scratch_root=workspace.root)
    if (path := locator.working_copy_path) is not None:
        root = local_parent_path(path, base)
        worktree = git.worktree_root(root)
        require_parent_repository_root(root, worktree)
        if worktree is not None:
            _require_committed_manifest(git, root)
        elif (
            locked is None
            and root.is_dir()
            and not git.is_bare_repository(root)
            and not _has_manifest(root)
        ):
            # Preserve the validation error for local, non-Git single templates.
            raise ScafValidationError(
                "A Compose parent with a root scaf.yaml is required."
            )
        source = workspace.resolve(str(root), ref, base, locked=locked)
    else:
        source = locator.resolve_git_source(workspace, git, ref, base, locked=locked)
    return _resolved_compose_parent(
        source, inspect_managed_path(source.root, "scaf.yaml").kind
    )


def resolve_dispatch(
    workspace: ResolutionWorkspace,
    parent_repo: str,
    vcs_ref: str | None,
    invocation_dir: Path,
    fallback: FallbackRequest,
) -> DispatchResult:
    """Dispatch from a stable tree, retaining the single local HEAD worker if needed."""
    _contain_copier_clones(workspace)
    locator = ParentLocator.parse(parent_repo)
    local_root = None
    compose_snapshot = None
    git = GitClient(scratch_root=workspace.root)

    if (path := locator.working_copy_path) is not None:
        local_root = local_parent_path(path, invocation_dir)
        parent_repo = str(local_root)
        worktree = git.worktree_root(local_root)
        if worktree != local_root:
            bare = git.is_bare_repository(local_root)
            if not local_root.is_dir() or bare:
                if bare or git.is_bundle(local_root):
                    source = workspace.resolve(
                        parent_repo, vcs_ref, invocation_dir, allow_local_archive=True
                    )
                    if not _has_manifest(source.root):
                        return SingleTemplate(
                            _copier_git_locator(source.resolved_locator), source.commit
                        )
                raise ScafResolveError(
                    f"Template {parent_repo!r} is not a working directory; "
                    "use a file:// URL for a bare Git repository or bundle."
                )
            if _has_manifest(local_root):
                require_parent_repository_root(local_root, worktree)
                raise ScafResolveError(
                    f"Compose parent {parent_repo!r} must be a clean Git working tree."
                )
            return SingleTemplate(parent_repo)

        _require_committed_manifest(git, local_root)
        if vcs_ref == "HEAD" or (
            vcs_ref is None
            and highest_release_tag(git.list_refs(local_root, "refs/tags")) is None
        ):
            worker = workspace.enter_context(
                fallback.worker(_copier_git_locator(parent_repo), "HEAD")
            )
            snapshot = Copier81Compatibility.template_snapshot(worker)
            if not _has_manifest(snapshot):
                return worker
            compose_snapshot = snapshot

        source = workspace.resolve(
            parent_repo,
            vcs_ref,
            invocation_dir,
            require_clean=False,
            allow_sparse=True,
        )
    else:
        source = locator.resolve_git_source(workspace, git, vcs_ref, invocation_dir)
    manifest = inspect_managed_path(source.root, "scaf.yaml")
    if local_root is not None and (
        compose_snapshot is not None or manifest.kind != "missing"
    ):
        if git.is_sparse(local_root):
            raise ScafResolveError(
                f"Local Git parent {parent_repo!r}: sparse checkouts are unsupported; use a full clone."
            )
        if not git.is_clean(local_root):
            raise ScafResolveError(
                f"Local Git parent {parent_repo!r} is dirty: commit or remove local changes first."
            )
    if compose_snapshot is not None and (
        manifest.kind == "missing" or git.head(compose_snapshot) != source.commit
    ):
        raise ScafResolveError(
            f"Local Git parent {parent_repo!r} changed during dispatch; retry create."
        )
    if manifest.kind == "missing":
        return SingleTemplate(
            _copier_git_locator(source.resolved_locator), source.commit
        )
    return _resolved_compose_parent(source, manifest.kind)


def resolve_child(
    workspace: ResolutionWorkspace,
    parent: ResolvedSource | Path,
    spec: DependencySpec,
    *,
    locked: LockedSource | None = None,
) -> ResolvedSource:
    """A Path parent supplies the local base directory for child locators."""
    child_locator = normalize_copier_git_locator(spec.repo)
    parent_is_remote = isinstance(parent, ResolvedSource) and is_remote(
        parent.resolved_locator
    )
    if (
        parent_is_remote
        and not is_remote(child_locator)
        and not Path(child_locator).is_absolute()
    ):
        raise ScafResolveError(
            f"Child {spec.name!r} has a relative repo {spec.repo!r}; "
            "use a Git URL or an absolute path with a remote Compose parent."
        )
    base = parent
    if isinstance(parent, ResolvedSource):
        base = parent.root if parent_is_remote else Path(parent.resolved_locator)
    source = workspace.resolve(spec.repo, spec.ref, base, locked=locked)
    if _has_manifest(source.root):
        raise ScafValidationError(
            f"Child {spec.name!r} contains scaf.yaml; Compose must be flat."
        )
    return source


def resolve_composition(
    request: CandidateRequest,
    *,
    locked_children: Mapping[str, LockedSource] | None = None,
) -> CompositionAnalysis:
    _contain_copier_clones(request.workspace)
    parent = request.parent.source
    manifest = load_manifest(parent.root, __version__)
    selections = []
    inputs = request.answers
    with parent_questions(
        parent,
        inputs.values,
        inputs.defaults,
        inputs.interactive,
        inputs.ignore_removed,
        stored=inputs.stored,
        require_secret_defaults=inputs.require_secret_defaults,
        declarations=request.parent.config,
    ) as questions:
        stored = {
            "parent": storable_answers(questions.answers, questions.secret_questions)
        }
        for spec in manifest.dependencies:
            source = resolve_child(
                request.workspace,
                parent,
                spec,
                locked=(
                    locked_children.get(spec.name)
                    if locked_children is not None
                    else None
                ),
            )
            supplied = evaluate_answer_mapping(
                spec.name,
                spec.answers,
                questions.render_answers,
                questions.environment,
                parent_question_names=questions.question_names,
            )
            inherited = mapped_secret_questions(
                spec.name,
                spec.answers,
                questions.secret_questions,
                questions.environment,
            )
            with child_questions(
                spec.name, source, supplied.values, typed_names=supplied.typed_names
            ) as child:
                stored[spec.name] = storable_answers(
                    child.answers,
                    child.secret_questions | inherited,
                    owner=f"Child {spec.name!r}",
                )
                selections.append((spec, source, child.answers))

    children = tuple(
        render_child(spec.name, source, spec, values, request.folder_name)
        for spec, source, values in selections
    )
    required_paths = sorted(
        path for path, rule in manifest.compose.items() if isinstance(rule, RenderRule)
    )
    context = build_parent_context(children, required_paths)
    rendered_parent = render_parent(
        parent,
        questions.render_answers,
        context,
        request.folder_name,
        finalize_tasks=request.finalize_tasks,
        declarations=request.parent.config,
    )
    classifications = {}
    for child in children:
        suppressed = set(child.suppressed)
        classifications[child.name] = {
            "excluded": child.excluded,
            "suppressed": child.suppressed,
            "context": child.context_paths,
            "pass_through": tuple(
                path for path in child.files if path not in suppressed
            ),
        }
    ownership = analyze_ownership(manifest, children, rendered_parent.files)
    return CompositionAnalysis(
        parent,
        manifest,
        questions.answers,
        children,
        rendered_parent,
        classifications,
        ownership,
        stored,
    )


def build_compose_candidate(analysis: CompositionAnalysis) -> ComposeCandidate:
    ownership = require_ownership_map(analysis.ownership)
    files = compose_files(ownership)
    state = build_project_state(
        analysis.manifest,
        analysis.parent,
        {child.name: child.source for child in analysis.children},
        analysis.storable_answers,
        {path: output.owner for path, output in ownership.items()},
        files,
        classifications=analysis.classifications,
    )
    return ComposeCandidate(analysis, files, state)
