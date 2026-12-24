"""Client-side revision and branch helpers; lifecycle vocabulary and decisions belong to the Go server."""

from dataclasses import dataclass
import hashlib
import re


_BRANCH_ITEM = re.compile(r"[0-9a-f]{32}--([a-z0-9]+(?:-[a-z0-9]+)*)")


@dataclass(frozen=True)
class Revision:
    head: str
    base: str


def item_digest(item_id: str) -> str:
    return hashlib.sha256(item_id.encode()).hexdigest()


def item_branch(item_id: str) -> str:
    """Deterministic PR head branch shared by direct clients and the server."""
    digest = item_digest(item_id)
    match = _BRANCH_ITEM.fullmatch(item_id)
    if match and len(match[1]) <= 40:
        return f"phalanx/{match[1]}-{digest[:12]}"
    return f"phalanx/{digest}"