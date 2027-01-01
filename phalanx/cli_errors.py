"""Operational errors the CLI reports without importing command implementations."""


class GitHubError(Exception):
    """Provider rejection or failed read."""

    def __init__(self, operation: str, reason: str, status: int | None = None, *,
                 retry_after_seconds: int | None = None):
        self.status = status
        self.operation = operation
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"{operation}: {reason}")


class ReconcilerError(RuntimeError):
    pass


class WorkspaceError(RuntimeError):
    """Workspace preparation, verification, or cleanup could not proceed."""


class WorkspaceGitError(WorkspaceError):
    """Git itself failed, so nothing was established about the workspace."""
