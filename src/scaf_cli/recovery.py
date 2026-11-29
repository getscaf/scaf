"""Restart recovery for composed projects, under the project lock.

The journal records which directories were absent at prepare, not their later
inode identities. Cold rollback can remove a real, empty directory created by
another program at that exact recorded path; it never removes one recursively.
"""

from pathlib import Path

from .journal import journal_name
from .project_lock import require_project_lock
from .transaction_fs import describe
from .transactions import rollback_prepared


def recover_transactions(project_root: Path) -> None:
    """Roll back prepared updates; clean other journals without applying them."""
    project = require_project_lock(project_root)
    with describe("recover transactions at", project.metadata.path / "transactions"):
        with project.metadata.child("transactions", missing_ok=True) as transactions:
            if transactions is None:
                return
            for name in transactions.names():
                identifier, marker = journal_name(name)
                project.validate()
                project.metadata.verify_child(transactions)
                if marker == "prepared":
                    rollback_prepared(project, transactions, name, identifier)
                else:
                    if marker in {"committed", "aborted"}:
                        # A previous process may have failed to fsync the marker.
                        # Persist that name before deleting any of its contents.
                        transactions.sync()
                    transactions.remove_tree(name)
