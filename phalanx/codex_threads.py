"""Open and manage Phalanx threads through a local Codex app-server.

The thread is started by path (`thread/start` with `cwd`), so no Codex project has to be
registered for the worktrees folder. Recovery is by the writer nonce: before starting a
thread, only the first turn of each thread at this exact worktree is requested when
supported. A thread whose kickoff carries the nonce is reused after an interrupted launch.
"""

from hashlib import sha256
import os
from pathlib import Path
import sys
import time

from . import codex_install
from .charter import ShiftError
from .claude_code import _same_path
from .codex_rpc import AppServer, ProtocolMismatch, RequestError, SOCKET_REPAIR, STDIO_REPAIR
from .file_lock import wait_file_lock
from .git import git_text


READINESS_METHOD = "windowsSandbox/readiness"
SANDBOX_REPAIR = ("Restore native Windows sandbox readiness in Codex, then retry on the next Captain heartbeat")
INSTALL_REPAIR = ("Restart only that app-server from the current installation, as docs/codex-launch.md describes "
                  "under Recover a stale Windows app-server, then retry on the next Captain heartbeat")


def _unknown_method(error, method):
    return error.code == -32601 or (error.code == -32600 and f"unknown variant `{method}`" in str(error))


def readiness(*, command=None, socket_path=None, timeout=5):
    """Inspect the launch endpoint without opening a thread, running a command or setting up Windows."""
    result = {"app_server": "unavailable", "windows_sandbox": "unknown", "blocker": None}
    repair = STDIO_REPAIR if command else SOCKET_REPAIR
    try:
        with AppServer(command, timeout, socket_path=socket_path, proxy=True, experimental=True) as server:
            result["app_server"] = "reachable"
            try:
                _check_sandbox(server, result)
            except (OSError, RequestError):
                result["blocker"] = f"Codex app-server initialized but could not report sandbox readiness. {repair}."
            # A removed installation breaks every native command, so its repair comes first.
            missing = codex_install.missing_component(server)
            if missing:
                result.update(app_server="stale_installation", blocker=(
                    f"Codex app-server is reachable, but its installed {missing} is missing, usually after a "
                    f"desktop app update. {INSTALL_REPAIR}."))
    except ImportError:
        result["blocker"] = "Codex socket client dependency is missing. Adopt the current Phalanx client and retry."
    except ProtocolMismatch as error:
        result.update(app_server="protocol_mismatch", blocker=str(error))
    except (OSError, RequestError):
        result["blocker"] = f"Codex app-server could not initialize over the configured transport. {repair}."
    return result


def _check_sandbox(server, result):
    try:
        reply = server.call(READINESS_METHOD)
    except RequestError as error:
        if not _unknown_method(error, READINESS_METHOD):
            raise
        result["windows_sandbox"] = "unsupported"
        return
    status = reply.get("status") if isinstance(reply, dict) else None
    platform = server.hello.get("platformOs", sys.platform)
    if status not in ("ready", "notConfigured", "updateRequired"):
        result["blocker"] = f"Codex returned an unrecognized Windows sandbox status. {SANDBOX_REPAIR}."
        return
    result["windows_sandbox"] = status
    if status == "updateRequired" or (status == "notConfigured" and platform in ("windows", "win32")):
        result["blocker"] = f"Codex Windows sandbox reports {status}. {SANDBOX_REPAIR}."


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
        if not _unknown_method(error, "thread/turns/list"):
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


def open_worker_thread(launch, *, command=None, socket_path=None, timeout=120, bound_session=None, failed_turn=None):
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
    if not nonce or not isinstance(kickoff, str) or f"- Writer nonce: {nonce}" not in kickoff.splitlines():
        raise ShiftError("The launch kickoff must carry its full writer nonce")
    worktree = str(Path(worktree).resolve())
    roots = [worktree]
    for path in _git_dirs(worktree):
        if not any(_same_path(path, root) for root in roots):
            roots.append(path)

    def matches(message):
        return (f"- Writer nonce: {nonce}" in message.splitlines()
                or (message == launch.get("launch_prompt") and message.startswith(f"Phalanx writer nonce {nonce} ")))
    if bound_session:
        try:
            with AppServer(command, timeout, proxy=True, experimental=True, socket_path=socket_path) as server:
                return _bound_thread(server, bound_session, worktree, roots, matches, failed_turn)
        except (OSError, RequestError, ImportError) as error:
            raise ShiftError(str(error)) from error
    return _launch_thread(worktree, kickoff, launch.get("session_name"), roots, matches, "writer nonce",
                          command, socket_path, timeout, approval_policy="never")


def open_captain_thread(cwd, kickoff, name, parent, *, config_path, command=None, socket_path=None, timeout=120):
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
                              "Captain launch identity", command, socket_path, timeout, approval_policy="on-request")


def _launch_thread(cwd, kickoff, name, roots, matches_kickoff, identity, command, socket_path, timeout, *, approval_policy):
    try:
        with AppServer(command, timeout, proxy=True, experimental=True, socket_path=socket_path) as server:
            return _open_thread(server, cwd, kickoff, name, roots, matches_kickoff, identity, approval_policy)
    except (OSError, RequestError, ImportError) as error:
        raise ShiftError(str(error)) from error


def rename_thread(thread_id, name, *, command=None, socket_path=None, timeout=120):
    try:
        with AppServer(command, timeout, proxy=True, socket_path=socket_path) as server:
            if not isinstance(server.call("thread/name/set", {"threadId": thread_id, "name": name}), dict):
                raise ShiftError("Codex thread/name/set did not confirm the rename")
    except (OSError, RequestError, ImportError) as error:
        raise ShiftError(str(error)) from error


def _bound_thread(server, thread_id, cwd, roots, matches_kickoff, failed_turn):
    params = {"threadId": thread_id}
    thread = (server.call("thread/read", params) or {}).get("thread") or {}
    if (thread.get("id") != thread_id or not _same_path(thread.get("cwd"), cwd)
            or not matches_kickoff(_first_message(server, thread_id))):
        raise ShiftError("The confirmed Codex thread did not verify against the item worktree and writer nonce")
    result = {"session_id": thread_id, "reused": True, "cwd": cwd}
    if failed_turn is None:
        return result
    page = server.call("thread/turns/list", {**params, "limit": 1, "sortDirection": "desc", "itemsView": "full"}) or {}
    latest = next(iter(page.get("data") or []), {})
    marker = f"Phalanx runtime recovery after turn {failed_turn}."
    if any(text.startswith(marker + "\n") for item in latest.get("items") or []
           if item.get("type") == "userMessage" for text in _texts(item)):
        return {**result, "recovery": "already_sent"}
    if latest.get("id") != failed_turn or latest.get("status") not in {"failed", "interrupted", "completed"}:
        raise ShiftError("The reported failed turn is no longer the latest finished turn; inspect the existing thread")
    resumed = (server.call("thread/resume", {**params, "excludeTurns": True}) or {}).get("thread") or {}
    if resumed.get("id") != thread_id or not _same_path(resumed.get("cwd"), cwd):
        raise ShiftError("Codex thread/resume did not confirm the bound thread and worktree")
    if (resumed.get("status") or {}).get("type") == "active":
        raise ShiftError("The bound Codex thread is already active; inspect it before retrying")
    _start_turn(server, thread_id, f"{marker}\nThe native runtime is reachable again. Verify `work status` and "
                "continue the current assignment using the existing writer and worktree.", roots, "never")
    return {**result, "recovery": "started"}


def _start_turn(server, thread_id, text, roots, approval_policy):
    return server.call("turn/start", {
        "threadId": thread_id, "input": [{"type": "text", "text": text}],
        "approvalPolicy": approval_policy,
        "sandboxPolicy": {"type": "workspaceWrite", "writableRoots": roots, "networkAccess": True},
    })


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
    _start_turn(server, thread_id, kickoff, roots, approval_policy)
    # Recovery uses the recorded first message, so return only once it is durable.
    while True:
        if matches_kickoff(_first_message(server, thread_id)):
            return result
        if time.monotonic() >= server.deadline:
            raise ShiftError(f"Codex thread {thread_id} has not recorded its kickoff yet; rerun to recover it "
                             f"by {identity}")
        time.sleep(0.5)
