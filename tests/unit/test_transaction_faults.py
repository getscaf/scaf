"""Fail each occurrence of each mutating adapter operation on real projects."""

from collections import Counter

import pytest
from support.failing_file_ops import FailingFileOps
from support.transaction_projects import fixture_project, put, snapshot

from scaf_cli import transaction_fs
from scaf_cli.errors import ScafTransactionError
from scaf_cli.project_lock import project_lock
from scaf_cli.recovery import recover_transactions
from scaf_cli.state_files import load_project_state
from scaf_cli.transactions import commit_transaction, prepare_transaction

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
_PHASES = ("prepare and commit", "live rollback", "restart recovery")
_ROLLBACK = ("rename", ".committed")


def _exercise(root, phase, monkeypatch, *faults, committed_snapshot=None):
    previous, plan = fixture_project(root)
    original = snapshot(root)
    location = root / ".scaf/transactions"
    real = transaction_fs.file_ops
    with monkeypatch.context() as patch:
        if phase == "restart recovery":
            with project_lock(root):
                transaction = prepare_transaction(root, plan, previous)
                interrupted = FailingFileOps(real, _ROLLBACK, ("replace", "/old.txt"))
                patch.setattr(transaction_fs, "file_ops", interrupted)
                with pytest.raises(ScafTransactionError, match="rollback failed"):
                    commit_transaction(transaction)
                assert transaction.journal_root.is_dir()
            for name in (".aa.tmp", "bb.committed", "cc.aborted"):
                put(location, f"{name}/partial/file", b"cleanup only", 0o600)
        adapter = FailingFileOps(
            real, *((_ROLLBACK,) if phase == "live rollback" else ()), *faults
        )
        patch.setattr(transaction_fs, "file_ops", adapter)
        try:
            with project_lock(root):
                if phase == "restart recovery":
                    recover_transactions(root)
                else:
                    commit_transaction(prepare_transaction(root, plan, previous))
        except ScafTransactionError as error:
            assert "injected" in str(error), str(error)
            assert faults or phase == "live rollback"
        else:
            assert not faults and phase != "live rollback"
        assert not adapter.faults
    marks = (
        set(entry.name.rsplit(".", 1)[-1] for entry in location.iterdir())
        if location.exists()
        else set()
    )
    before_recovery = snapshot(root)
    committed = before_recovery != original and "prepared" not in marks
    if committed:
        assert phase == "prepare and commit"
        if committed_snapshot is not None:
            assert before_recovery == committed_snapshot
        assert load_project_state(root) == plan.result_state
        assert (root / ".github/workflows/ci.yml").read_bytes() == b"new bytes"
        assert (root / "existing/update").read_bytes() == b"replacement"
        assert (root / "existing/update").stat().st_mode & 0o777 == 0o644
        assert not (root / "old.txt").exists()
        assert not list(root.rglob("*.scaf-tmp"))
    if not ("prepared" in marks or committed):
        assert before_recovery == original
    with project_lock(root):
        recover_transactions(root)
    assert snapshot(root) == (before_recovery if committed else original)
    if not committed:
        assert load_project_state(root) == previous
        assert not (root / ".github").exists()
    assert not location.exists() or not list(location.iterdir())
    if phase == "live rollback":
        start = next(
            i
            for i, (action, path) in enumerate(adapter.calls)
            if action == "rename" and path.endswith(".committed")
        )
        return adapter.calls[start + 1 :], None
    return adapter.calls, before_recovery if committed else None


@pytest.fixture(scope="module", params=_PHASES)
def phase_trace(request, tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        trace, committed = _exercise(
            tmp_path_factory.mktemp("recorded"), request.param, patch
        )
    return request.param, trace, committed


@pytest.mark.parametrize("action", _ACTIONS)
def test_failure_at_each_recorded_occurrence(
    tmp_path, monkeypatch, phase_trace, action
):
    phase, trace, committed = phase_trace
    counts = Counter(kind for kind, _ in trace)
    if phase == "prepare and commit":
        # The happy path must exercise every seam, including lock creation.
        assert counts[action], f"Missing {action} adapter calls"
        assert any(
            kind == "open_create" and path.endswith("/scaf.lock")
            for kind, path in trace
        )
        assert any(
            kind == "fsync" and path.endswith("/scaf.lock") for kind, path in trace
        )
        assert any(kind == "unlink" and ".committed/" in path for kind, path in trace)
    elif not counts[action]:
        pytest.skip(f"{phase} does not perform {action}")
    for occurrence in range(1, counts[action] + 1):
        try:
            _exercise(
                tmp_path / str(occurrence),
                phase,
                monkeypatch,
                (action, "", occurrence),
                committed_snapshot=committed,
            )
        except AssertionError as error:
            raise AssertionError(
                f"{phase}: {action} occurrence {occurrence}: {error}"
            ) from error
