class CleanupNote(str):
    """A Scaf cleanup diagnostic safe for the CLI to display."""


class ScafError(Exception):
    """Base class for user-facing Scaf errors."""


class ScafValidationError(ScafError):
    """The manifest, path, destination, strategy, or version is invalid."""


class ScafResolveError(ScafError):
    """A source or ref cannot resolve to a stable commit."""


class ScafAnswerError(ScafError):
    """A required child answer cannot be resolved."""


class ScafConflictError(ScafError):
    """A final output path has ambiguous ownership."""


class ScafTemplateError(ScafError):
    """A parent render, filter, context access, or task failed."""


class ScafUpdateConflictError(ScafError):
    """A safe update cannot preserve local project changes."""


class ScafTransactionError(ScafError):
    """A create commit, update commit, rollback, or recovery failed."""
