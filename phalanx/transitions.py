"""Client-facing lifecycle vocabulary; decisions belong to the Go server."""

from dataclasses import dataclass
from enum import StrEnum
import hashlib


class Stage(StrEnum):
    DEVELOPMENT = "development"
    SELF_REVIEW = "self_review"
    REPORT_DRAFTING = "report_drafting"
    REPORT_REVIEW = "report_review"
    REPORT_STORAGE = "report_storage"
    # A writer publishes the chosen PR mode after self-review, then the server follows
    # the reconciler's GitHub observations to delivery.
    PUBLICATION = "publication"
    DELIVERY = "delivery"


class Status(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_INPUT = "waiting_for_input"
    WAITING_FOR_EXTERNAL = "waiting_for_external"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Target(StrEnum):
    REPORT = "report"
    READY = "ready_for_check_in"
    MERGED = "checked_in"


class PublicationMode(StrEnum):
    READY = "ready"
    DRAFT = "draft"


class Outcome(StrEnum):
    SUCCEEDED = "succeeded"
    CHANGES_REQUIRED = "changes_required"
    NEEDS_INPUT = "needs_input"
    FAILED = "failed"


@dataclass(frozen=True)
class Revision:
    head: str
    base: str


def item_branch(item_id: str) -> str:
    """Deterministic PR head branch shared by direct clients and the server."""
    return f"phalanx/{hashlib.sha256(item_id.encode()).hexdigest()}"
