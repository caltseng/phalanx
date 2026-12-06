"""Client-side revision and branch helpers; lifecycle vocabulary and decisions belong to the Go server."""

from dataclasses import dataclass
import hashlib


@dataclass(frozen=True)
class Revision:
    head: str
    base: str


def item_branch(item_id: str) -> str:
    """Deterministic PR head branch shared by direct clients and the server."""
    return f"phalanx/{hashlib.sha256(item_id.encode()).hexdigest()}"