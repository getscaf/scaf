from pathlib import Path
from tempfile import TemporaryDirectory

from .candidate import require_parent_config, resolve_child, resolve_dispatch
from .copier_questions import validate_questions
from .errors import ScafValidationError
from .managed_paths import inspect_managed_path
from .manifest import ComposeManifest, load_manifest
from .reports import SourceSummary, ValidationReport
from .sources import ResolutionWorkspace, is_remote, normalize_copier_git_locator
from .version import __version__


def _offline_parent(locator: str, invocation_dir: Path) -> Path:
    local = normalize_copier_git_locator(locator)
    message = f"--offline needs a local parent path, not {locator!r}."
    if is_remote(local):
        raise ScafValidationError(message)
    try:
        root = (invocation_dir / Path(local).expanduser()).resolve(strict=True)
        if not root.is_dir():
            raise ScafValidationError(message)
    except (OSError, RuntimeError, ValueError) as error:
        raise ScafValidationError(message) from error
    return root


def _report(parent: str | SourceSummary, manifest: ComposeManifest) -> ValidationReport:
    children = tuple(spec.name for spec in manifest.dependencies)
    deferred = ["rendering and conflict detection (use scaf preview)"]
    deferred.extend(
        f"answers expressions for {spec.name}"
        for spec in manifest.dependencies
        if spec.answers
    )
    if isinstance(parent, str):
        deferred.append("parent clean-tree and commit selection")
        deferred.extend(f"child source and answer keys for {name}" for name in children)
    return ValidationReport(parent, children, tuple(sorted(deferred)))


def validate_parent(
    locator: str, offline: bool, invocation_dir: Path
) -> ValidationReport:
    if offline:
        root = _offline_parent(locator, invocation_dir)
        if inspect_managed_path(root, "scaf.yaml").kind != "regular":
            raise ScafValidationError(
                "--offline needs a local parent with a regular scaf.yaml."
            )
        manifest = load_manifest(root, __version__)
        require_parent_config(root)
        return _report(str(root), manifest)

    with (
        TemporaryDirectory(prefix="scaf-validate-") as scratch,
        ResolutionWorkspace(Path(scratch)) as workspace,
    ):
        dispatch = resolve_dispatch(
            workspace, locator, None, invocation_dir, fallback=None
        )
        parent = dispatch.source
        assert parent is not None
        manifest = load_manifest(parent.root, __version__)
        validate_questions(parent, {})
        for spec in manifest.dependencies:
            source = resolve_child(workspace, parent, spec)
            validate_questions(source, spec.answers, child_name=spec.name)
        return _report(
            SourceSummary(
                parent.locator, parent.requested_ref, parent.selected_ref, parent.commit
            ),
            manifest,
        )
