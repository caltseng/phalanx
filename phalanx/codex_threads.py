"""Open and manage Phalanx threads through a local Codex app-server.

The thread is started by path (`thread/start` with `cwd`), so no Codex project has to be
registered for the worktrees folder. Recovery is by the writer nonce: before starting a
thread, only the first turn of each thread at this exact worktree is requested when
supported. A thread whose kickoff carries the nonce is reused after an interrupted launch.
"""

from hashlib import sha256
import os
from pathlib import Path
import time

from .charter import ShiftError
from .codex_rpc import AppServer, RequestError
from .file_lock import wait_file_lock
from .git import git_text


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


def _first_message(server, thread_id):
    try:
        page = server.call("thread/turns/list", {
            "threadId": thread_id, "limit": 1, "sortDirection": "asc", "itemsView": "full",
        }) or {}
        turns = page.get("data") or []
    except RequestError as error:
        # Older Codex servers report unknown methods as invalid requests.
        if error.code != -32601 and not (
            error.code == -32600 and "unknown variant `thread/turns/list`" in str(error)
        ):
            raise
        reply = server.call("thread/read", {"threadId": thread_id, "includeTurns": True}) or {}
        turns = (reply.get("thread") or {}).get("turns") or []
    for turn in turns:
        for item in turn.get("items") or []:
            if isinstance(item, dict) and item.get("type") in ("userMessage", "user_message"):
                return "\n".join(_texts(item))
    return ""


def _matching_threads(server, cwd, matches_kickoff):
    matches, cursor = [], None
    while True:
        params = {"cwd": cwd, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = server.call("thread/list", params) or {}
        for summary in page.get("data") or []:
            if not _same_path(summary.get("cwd"), cwd):
                continue
            if matches_kickoff(_first_message(server, summary["id"])):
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
    return _launch_thread(worktree, kickoff, launch.get("session_name"), roots,
                          lambda message: nonce in message, "writer nonce", command, timeout,
                          approval_policy="never")


def open_captain_thread(cwd, kickoff, name, parent, *, config_path, command=None, timeout=120):
    """Start or recover the Captain for this predecessor (or the initial keeper)."""
    if not Path(cwd).is_absolute() or not Path(cwd).is_dir():
        raise ShiftError("A Codex Captain needs an existing absolute workspace path")
    if not isinstance(kickoff, str) or not kickoff.strip() or not isinstance(name, str) or not name.strip():
        raise ShiftError("A Codex Captain needs a kickoff and session name")
    cwd = str(Path(cwd).resolve())
    config_path = Path(config_path).resolve()
    scope = sha256(os.path.normcase(str(config_path)).encode()).hexdigest()
    marker = f"Phalanx Captain launch: {scope} {parent or 'bootstrap'}\n"
    lock = config_path.with_name(f".{config_path.name}.codex-captain.lock")
    with wait_file_lock(lock, error=ShiftError, timeout=timeout):
        return _launch_thread(cwd, marker + "\n" + kickoff, name, [cwd],
                              lambda message: message.startswith(marker),
                              "Captain launch identity", command, timeout, approval_policy="on-request")


def _launch_thread(cwd, kickoff, name, roots, matches_kickoff, identity, command, timeout, *, approval_policy):
    try:
        with AppServer(command, timeout, proxy=True, experimental=True) as server:
            return _open_thread(server, cwd, kickoff, name, roots, matches_kickoff, identity, approval_policy)
    except (OSError, RequestError) as error:
        raise ShiftError(str(error)) from error


def rename_thread(thread_id, name, *, command=None, timeout=120):
    try:
        with AppServer(command, timeout, proxy=True) as server:
            if not isinstance(server.call("thread/name/set", {"threadId": thread_id, "name": name}), dict):
                raise ShiftError("Codex thread/name/set did not confirm the rename")
    except (OSError, RequestError) as error:
        raise ShiftError(str(error)) from error


def _open_thread(server, cwd, kickoff, name, roots, matches_kickoff, identity, approval_policy):
    matches = _matching_threads(server, cwd, matches_kickoff)
    if len(matches) > 1:
        raise ShiftError(f"More than one Codex thread carries this {identity}; confirm one and stop the "
                         f"others before retrying: {', '.join(matches)}")
    if matches:
        return {"session_id": matches[0], "reused": True, "cwd": cwd}
    started = server.call("thread/start", {
        "cwd": cwd,
        "sandbox": "workspace-write",
        "approvalPolicy": approval_policy,
        "config": {"sandbox_workspace_write.writable_roots": roots,
                   "sandbox_workspace_write.network_access": True},
    }) or {}
    thread = started.get("thread") or {}
    thread_id = thread.get("id")
    if not thread_id or not _same_path(thread.get("cwd") or started.get("cwd"), cwd):
        raise ShiftError("Codex thread/start did not return a thread at the requested workspace")
    result = {"session_id": thread_id, "reused": False, "cwd": cwd, "writable_roots": roots}
    if name:
        try:
            server.call("thread/name/set", {"threadId": thread_id, "name": name})
        except RequestError as error:
            result["name_error"] = str(error)
    server.call("turn/start", {
        "threadId": thread_id, "input": [{"type": "text", "text": kickoff}],
        "approvalPolicy": approval_policy,
        "sandboxPolicy": {"type": "workspaceWrite", "writableRoots": roots, "networkAccess": True},
    })
    # Recovery uses the recorded first message, so return only once it is durable.
    while True:
        if matches_kickoff(_first_message(server, thread_id)):
            return result
        if time.monotonic() >= server.deadline:
            raise ShiftError(f"Codex thread {thread_id} has not recorded its kickoff yet; rerun to recover it "
                             f"by {identity}")
        time.sleep(0.5)
