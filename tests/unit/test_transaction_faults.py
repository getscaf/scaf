"""Sweep filesystem faults on copies of representative on-disk transactions.

The exhaustive sweep records and can fail every fsync, but does not physically
flush successful calls: it checks the visible state and recovery invariants,
not storage durability. Targeted fault and restart tests use real fsyncs.
"""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from shutil import copy2, copytree

import pytest
from support.failing_file_ops import FailingFileOps
from support.transaction_projects import (
    fixture_project,
    load_project_state,
    put,
    snapshot,
)

from scaf_cli import transaction_fs
from scaf_cli.errors import ScafTransactionError
from scaf_cli.project_lock import project_lock
from scaf_cli.reconciliation import ReconciliationPlan
from scaf_cli.recovery import recover_transactions
from scaf_cli.state_files import ProjectState
from scaf_cli.transactions import (
    PreparedTransaction,
    commit_transaction,
    prepare_transaction,
)

_ACTIONS = (
    "fsync",
    "replace",
    "rename",
    "mkdir",
    "unlink",
    "rmdir",
    "chmod",
    "open_create",
    "write",
)
_PREPARE_FAILURE = ("rename", ".prepared")
_MARKER_FAILURE = ("rename", ".committed")
_REPLACE_FAILURE = ("replace", "/existing/update")


@dataclass(frozen=True)
class Phase:
    image: str
    primary: tuple[str, str] | None = None


_PHASES = {
    "prepare": Phase("raw"),
    "commit": Phase("prepared"),
    "prepare cleanup": Phase("raw", _PREPARE_FAILURE),
    "live rollback": Phase("prepared", _MARKER_FAILURE),
    "live scratch cleanup": Phase("prepared", _REPLACE_FAILURE),
    "restart recovery": Phase("interrupted"),
}


@dataclass
class ProjectImages:
    roots: dict[str, Path]
    previous: ProjectState
    plan: ReconciliationPlan
    original: dict

    def clone(self, phase, destination):
        return copytree(
            self.roots[phase.image], destination, copy_function=copy2, symlinks=True
        )


def _prepared(root):
    (journal,) = (root / ".scaf/transactions").glob("*.prepared")
    return PreparedTransaction(journal.stem, root, journal)


@pytest.fixture(scope="module")
def images(tmp_path_factory):
    workspace = tmp_path_factory.mktemp("transaction-images")
    raw = workspace / "raw"
    previous, plan = fixture_project(raw)
    prepared = copytree(raw, workspace / "prepared", copy_function=copy2, symlinks=True)
    with project_lock(prepared):
        prepare_transaction(prepared, plan, previous)
    interrupted = copytree(
        prepared, workspace / "interrupted", copy_function=copy2, symlinks=True
    )
    with pytest.MonkeyPatch.context() as patch, project_lock(interrupted):
        transaction = _prepared(interrupted)
        adapter = FailingFileOps(
            transaction_fs.file_ops, _MARKER_FAILURE, ("replace", "/old.txt")
        )
        patch.setattr(transaction_fs, "file_ops", adapter)
        with pytest.raises(ScafTransactionError, match="rollback failed"):
            commit_transaction(transaction)
        assert transaction.journal_root.is_dir() and not adapter.faults
    for name in (".aa.tmp", "bb.committed", "cc.aborted"):
        put(
            interrupted / ".scaf/transactions",
            f"{name}/partial/file",
            b"cleanup only",
            0o600,
        )
    return ProjectImages(
        {"raw": raw, "prepared": prepared, "interrupted": interrupted},
        previous,
        plan,
        snapshot(raw),
    )


def _exercise(images, root, phase, monkeypatch, *faults, committed_snapshot=None):
    images.clone(phase, root)
    location = root / ".scaf/transactions"
    pending = (phase.primary,) if phase.primary else ()
    adapter = FailingFileOps(
        transaction_fs.file_ops, *pending, *faults, skip_physical_fsync=True
    )
    with monkeypatch.context() as patch:
        patch.setattr(transaction_fs, "file_ops", adapter)
        try:
            with project_lock(root):
                if phase.image == "raw":
                    prepare_transaction(root, images.plan, images.previous)
                elif phase.image == "prepared":
                    commit_transaction(_prepared(root))
                else:
                    recover_transactions(root)
        except ScafTransactionError as error:
            assert "injected" in str(error), str(error)
            assert faults or pending
        else:
            assert not faults and not pending
        assert not adapter.faults
        calls = list(adapter.calls)
        marks = (
            {entry.suffix for entry in location.iterdir()}
            if location.exists()
            else set()
        )
        if phase.image == "raw" and not (faults or pending):
            assert marks == {".prepared"}
        before_recovery = snapshot(root)
        committed = before_recovery != images.original and ".prepared" not in marks
        if committed:
            assert phase == _PHASES["commit"]
            if committed_snapshot is not None:
                assert before_recovery == committed_snapshot
            assert load_project_state(root) == images.plan.result_state
            assert (root / ".github/workflows/ci.yml").read_bytes() == b"new bytes"
            assert (root / "existing/update").read_bytes() == b"replacement"
            assert (root / "existing/update").stat().st_mode & 0o777 == 0o640
            assert not (root / "old.txt").exists()
            assert not list(root.rglob("*.scaf-tmp"))
        if not (".prepared" in marks or committed):
            assert before_recovery == images.original
        with project_lock(root):
            recover_transactions(root)
    assert snapshot(root) == (before_recovery if committed else images.original)
    if not committed:
        assert load_project_state(root) == images.previous
        assert not (root / ".github").exists()
    assert not location.exists() or not list(location.iterdir())
    if phase.primary:
        action, suffix = phase.primary
        start = next(
            i
            for i, (kind, path) in enumerate(calls)
            if kind == action and path.endswith(suffix)
        )
        calls = calls[start + 1 :]
    return calls, before_recovery if committed else None


@pytest.fixture(scope="module", params=list(_PHASES))
def phase_trace(request, images, tmp_path_factory):
    name = request.param
    phase = _PHASES[name]
    with pytest.MonkeyPatch.context() as patch:
        trace, committed = _exercise(
            images, tmp_path_factory.mktemp("recorded") / "project", phase, patch
        )
    return name, phase, trace, committed


def test_phase_boundary_coverage(phase_trace):
    name, _, trace, _ = phase_trace
    if name == "prepare":
        assert any(
            kind == "open_create" and path.endswith("/scaf.lock")
            for kind, path in trace
        )
        assert any(
            kind == "fsync" and path.endswith("/scaf.lock") for kind, path in trace
        )
    elif name == "commit":
        assert {kind for kind, _ in trace} == set(_ACTIONS)
        assert any(kind == "unlink" and ".committed/" in path for kind, path in trace)
    elif name == "prepare cleanup":
        assert sum(kind == "unlink" and ".tmp/" in path for kind, path in trace) == 13
    elif name == "live scratch cleanup":
        assert (
            sum(kind == "unlink" and path.endswith(".scaf-tmp") for kind, path in trace)
            == 1
        )
    elif name in {"live rollback", "restart recovery"}:
        assert sum(kind == "mkdir" for kind, _ in trace) == 0


def test_failure_at_each_recorded_occurrence(
    tmp_path, monkeypatch, images, phase_trace
):
    name, phase, trace, committed = phase_trace
    for action, count in Counter(kind for kind, _ in trace).items():
        for occurrence in range(1, count + 1):
            try:
                _exercise(
                    images,
                    tmp_path / f"{action}-{occurrence}",
                    phase,
                    monkeypatch,
                    (action, "", occurrence),
                    committed_snapshot=committed,
                )
            except AssertionError as error:
                raise AssertionError(
                    f"{name}: {action} occurrence {occurrence}: {error}"
                ) from error
