from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .candidate import (
    AnswerInputs,
    CandidateRequest,
    resolve_composition,
    resolve_dispatch,
)
from .create import load_create_answers
from .manifest import ConcatRule, PreferRule
from .reports import ComposeRuleSummary, PreviewReport, SourceSummary
from .sources import ResolutionWorkspace, ResolvedSource


@dataclass(frozen=True)
class PreviewOptions:
    parent_repo: str
    vcs_ref: str | None
    answers_file: Path | None
    defaults: bool


def _summarize(source: ResolvedSource, locator: str) -> SourceSummary:
    return SourceSummary(
        locator, source.requested_ref, source.selected_ref, source.commit
    )


def preview_parent(options: PreviewOptions, invocation_dir: Path) -> PreviewReport:
    answers_file = (
        None if options.answers_file is None else invocation_dir / options.answers_file
    )
    data = load_create_answers(answers_file, injected={})
    inputs = AnswerInputs(data, options.defaults, not options.defaults, False)
    with (
        TemporaryDirectory(prefix="scaf-preview-") as scratch,
        ResolutionWorkspace(Path(scratch)) as workspace,
    ):
        dispatch = resolve_dispatch(
            workspace,
            options.parent_repo,
            options.vcs_ref,
            invocation_dir,
            fallback=None,
        )
        assert dispatch.source is not None
        analysis = resolve_composition(
            CandidateRequest(
                workspace, dispatch.source, inputs, folder_name="scaf-preview"
            )
        )
        rules = []
        for path, rule in analysis.manifest.compose.items():
            if isinstance(rule, ConcatRule):
                sources = rule.sources
            elif isinstance(rule, PreferRule):
                sources = (rule.source,)
            else:
                sources = ("parent",)
            rules.append(ComposeRuleSummary(path, rule.strategy, sources))
        return PreviewReport(
            _summarize(analysis.parent, options.parent_repo),
            tuple(
                _summarize(child.source, spec.repo)
                for spec, child in zip(
                    analysis.manifest.dependencies, analysis.children, strict=True
                )
            ),
            analysis.classifications,
            analysis.ownership,
            tuple(rules),
        )
