"""Recorded native session identities; never launch or probe an application."""

import re


NATIVE_ID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
PREFIX = {"copilot-app": "ghapp://sessions/", "codex": "codex://threads/"}


def session_reference(reference, runtime=None):
    """Keep opaque references intact instead of guessing their host."""
    prefix = PREFIX.get(runtime)
    if prefix and re.fullmatch(NATIVE_ID, reference):
        return prefix + reference
    return reference
