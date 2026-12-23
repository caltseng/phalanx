"""Cooperative deadline for scheduled read-only inventory."""

from contextvars import ContextVar
from time import monotonic


deadline = ContextVar("preview_deadline", default=None)


class PreviewBudgetExceeded(RuntimeError):
    def __init__(self):
        super().__init__("Scheduled preview exceeded its time budget; use manual dry-run to inspect")


def remaining(timeout):
    end = deadline.get()
    if end is None:
        return timeout
    left = end - monotonic()
    if left <= 0:
        raise PreviewBudgetExceeded()
    return min(timeout, left)
