"""Open a Codex worker thread at an item's prepared worktree through a local Codex app-server.

The thread is started by path (`thread/start` with `cwd`), so no Codex project has to be
registered for the worktrees folder. Recovery is by the writer nonce: before starting a
thread, every thread whose cwd is exactly this worktree is read, and one whose first message
carries the nonce is reused, so a retry after an interrupted launch never opens a second writer.
"""

import os
from pathlib import Path
import time

from .charter import ShiftError
from .codex_rpc import AppServer, RequestError
from .git import git_text


APPROVAL_POLICY = "never"


def _same_path(left, right):
    return bool(left and right) and os.path.normcase(os.path.normpath(left)) == os.path.normcase(
        os.path.normpath(right))


def _git_dirs(worktree):
    output = git_text(worktree, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir",
                      error=ShiftError)
    return [line.strip() for line in output.splitlines() if line.strip()]


def _texts(value):
    """Yield text fragments of a user message item in any of the app-server's item shapes."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for part in value:
            yield from _texts(part)
    elif isinstance(value, dict):
        for key in ("text", "content", "input"):
            yield from _texts(value.get(key))


def _first_message(thread):
    for turn in thread.get("turns") or []:
        for item in turn.get("items") or []:
            if isinstance(item, dict) and item.get("type") in ("userMessage", "user_message"):
                return "\n".join(_texts(item))
    return ""


def _matching_threads(server, worktree, nonce):
    matches, cursor = [], None
    while True:
        params = {"cwd": worktree, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = server.call("thread/list", params) or {}
        for summary in page.get("data") or []:
            if not _same_path(summary.get("cwd"), worktree):
                continue
            thread = server.call("thread/read", {"threadId": summary["id"], "includeTurns": True}) or {}
            if nonce in _first_message(thread.get("thread") or {}):
                matches.append(summary["id"])
        cursor = page.get("nextCursor")
        if not cursor:
            return matches


def open_worker_thread(launch, *, command=None, timeout=120):
    """Start, or recover by nonce, the Codex thread for a `shift launch` result.

    Returns the native thread ID. The thread runs at the exact prepared worktree with
    workspace-write access for it and its Git directories, without command approval prompts.
    """
    worktree = launch.get("worktree")
    identity = launch.get("session_identity") or {}
    nonce = identity.get("writer_nonce")
    kickoff = launch.get("kickoff")
    if not worktree or not Path(worktree).is_absolute() or not Path(worktree).is_dir():
        raise ShiftError("The launch has no existing absolute item worktree")
    if not nonce or not isinstance(kickoff, str) or nonce not in kickoff:
        raise ShiftError("The launch kickoff must carry its full writer nonce")
    worktree = str(Path(worktree).resolve())
    roots = [worktree]
    for path in _git_dirs(worktree):
        if not any(_same_path(path, root) for root in roots):
            roots.append(path)
    try:
        with AppServer(command, timeout, proxy=True) as server:
            return _open_thread(server, launch, worktree, nonce, roots)
    except (OSError, RequestError) as error:
        raise ShiftError(str(error)) from error


def _open_thread(server, launch, worktree, nonce, roots):
    matches = _matching_threads(server, worktree, nonce)
    if len(matches) > 1:
        raise ShiftError("More than one Codex thread carries this writer nonce; confirm one and stop the "
                         f"others before retrying: {', '.join(matches)}")
    if matches:
        return {"session_id": matches[0], "reused": True, "cwd": worktree}
    started = server.call("thread/start", {
        "cwd": worktree,
        "sandbox": "workspace-write",
        "approvalPolicy": APPROVAL_POLICY,
        "config": {"sandbox_workspace_write.writable_roots": roots,
                   "sandbox_workspace_write.network_access": True},
    }) or {}
    thread = started.get("thread") or {}
    thread_id = thread.get("id")
    if not thread_id or not _same_path(thread.get("cwd") or started.get("cwd"), worktree):
        raise ShiftError("Codex thread/start did not return a thread at the item worktree")
    if launch.get("session_name"):
        try:
            server.call("thread/name/set", {"threadId": thread_id, "name": launch["session_name"]})
        except RequestError:
            pass  # A name is cosmetic; the nonce identifies the writer.
    server.call("turn/start", {
        "threadId": thread_id, "input": [{"type": "text", "text": launch["kickoff"]}],
        "approvalPolicy": APPROVAL_POLICY,
        "sandboxPolicy": {"type": "workspaceWrite", "writableRoots": roots, "networkAccess": True},
    })
    # Recovery finds a writer by its recorded first message, so return only once it is durable.
    while True:
        reply = server.call("thread/read", {"threadId": thread_id, "includeTurns": True}) or {}
        if nonce in _first_message(reply.get("thread") or {}):
            return {"session_id": thread_id, "reused": False, "cwd": worktree, "writable_roots": roots}
        if time.monotonic() >= server.deadline:
            raise ShiftError(f"Codex thread {thread_id} has not recorded its kickoff yet; rerun to recover it "
                             "by nonce before confirming any writer")
        time.sleep(0.5)
