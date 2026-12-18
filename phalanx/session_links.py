"""Recorded native session identities; never launch or probe an application."""

import re
from urllib.parse import urlencode


NATIVE_ID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
PREFIX = {"copilot-app": "ghapp://sessions/", "codex": "codex://threads/",
          "claude-code": "claude-code://sessions/"}
# Runtimes whose workers open by worktree path and need no shared native workspace.
PATH_LAUNCHED = {"codex", "claude-code"}
WORKSPACE_PLACEHOLDER = "SET_NATIVE_WORKSPACE"


def has_session_workspace(config):
    workspace = config.get("session_workspace")
    return isinstance(workspace, str) and bool(workspace.strip()) and workspace.strip() != WORKSPACE_PLACEHOLDER


def session_reference(reference, runtime=None):
    """Keep opaque references intact instead of guessing their host."""
    prefix = PREFIX.get(runtime)
    if prefix and re.fullmatch(NATIVE_ID, reference):
        return prefix + reference
    return reference


def captain_lookup_route(session_ref=None):
    route = "/v1/captains/current"
    return route if session_ref is None else route + "?" + urlencode({"session_ref": session_ref})
