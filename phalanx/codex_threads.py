"""Open a Codex worker thread at an item's prepared worktree through a local Codex app-server.

The thread is started by path (`thread/start` with `cwd`), so no Codex project has to be
registered for the worktrees folder. Recovery is by the writer nonce: before starting a
thread, every thread whose cwd is exactly this worktree is read, and one whose first message
carries the nonce is reused, so a retry after an interrupted launch never opens a second writer.
"""

import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import tempfile
import threading
import time

from .charter import ShiftError


DEFAULT_COMMAND = ("codex", "app-server", "proxy")
APPROVAL_POLICY = "on-request"


def _same_path(left, right):
    return bool(left and right) and os.path.normcase(os.path.normpath(left)) == os.path.normcase(
        os.path.normpath(right))


def _git_dirs(worktree):
    try:
        output = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
            capture_output=True, text=True, check=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ShiftError(f"Cannot resolve the worktree's Git directories: {error}") from None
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


class AppServer:
    """Minimal newline-delimited JSON-RPC client for `codex app-server` (or its proxy)."""

    def __init__(self, command, timeout):
        # A file, not a pipe, so a chatty server can't block on stderr; it explains early exits.
        self.stderr = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
        try:
            self.process = subprocess.Popen(list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.stderr, text=True, encoding="utf-8")
        except OSError as error:
            self.stderr.close()
            raise ShiftError(f"Cannot start the Codex app-server client {command[0]}: {error.strerror or error}") \
                from None
        self.lines = Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.deadline = time.monotonic() + timeout
        self.next_id = 0

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def notify(self, method, params=None):
        message = {"method": method}
        if params is not None:
            message["params"] = params
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def call(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        self.process.stdin.write(json.dumps({"id": request_id, "method": method, "params": params}) + "\n")
        self.process.stdin.flush()
        while True:
            remaining = self.deadline - time.monotonic()
            try:
                line = self.lines.get(timeout=max(remaining, 0))
            except Empty:
                raise ShiftError(f"Codex app-server did not answer {method} in time") from None
            if line is None:
                self.process.wait(timeout=10)
                self.stderr.seek(0)
                detail = self.stderr.read().strip()[-300:]
                raise ShiftError(f"Codex app-server exited before answering {method}"
                                 + (f": {detail}" if detail else ""))
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            # Server requests and notifications are not answers; approvals stay with the native client.
            if isinstance(reply, dict) and reply.get("id") == request_id and "method" not in reply:
                if "error" in reply:
                    error = reply["error"]
                    message = error.get("message") if isinstance(error, dict) else error
                    raise ShiftError(f"Codex {method} failed: {str(message)[:300]}")
                return reply.get("result") or {}

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)
        self.reader.join(timeout=10)
        if not self.reader.is_alive():
            self.process.stdout.close()
        self.stderr.close()


def _matching_threads(server, worktree, nonce):
    matches, cursor = [], None
    while True:
        params = {"cwd": worktree, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = server.call("thread/list", params)
        for summary in page.get("data") or []:
            if not _same_path(summary.get("cwd"), worktree):
                continue
            thread = server.call("thread/read", {"threadId": summary["id"], "includeTurns": True}).get("thread") or {}
            if nonce in _first_message(thread):
                matches.append(summary["id"])
        cursor = page.get("nextCursor")
        if not cursor:
            return matches


def open_worker_thread(launch, *, command=None, timeout=120):
    """Start, or recover by nonce, the Codex thread for a `shift launch` result.

    Returns the native thread ID. The thread runs at the exact prepared worktree with
    workspace-write access confined to it and its Git directories, and keeps Codex's own
    approval prompts.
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
    if command is None:
        executable = shutil.which(DEFAULT_COMMAND[0])
        if not executable:
            raise ShiftError("Codex CLI not found on PATH; install the packaged Codex CLI "
                             "or set codex_app_server in the shift config")
        command = [executable, *DEFAULT_COMMAND[1:]]
    server = AppServer(command, timeout)
    try:
        server.call("initialize", {"clientInfo": {"name": "phalanx", "title": "Phalanx", "version": "1"}})
        server.notify("initialized")
        matches = _matching_threads(server, worktree, nonce)
        if len(matches) > 1:
            raise ShiftError("More than one Codex thread carries this writer nonce; confirm one and stop the "
                             f"others before retrying: {', '.join(matches)}")
        if matches:
            return {"session_id": matches[0], "reused": True, "cwd": worktree}
        started = server.call("thread/start", {"cwd": worktree, "sandbox": "workspace-write",
                                               "approvalPolicy": APPROVAL_POLICY})
        thread = started.get("thread") or {}
        thread_id = thread.get("id")
        if not thread_id or not _same_path(thread.get("cwd") or started.get("cwd"), worktree):
            raise ShiftError("Codex thread/start did not return a thread at the item worktree")
        if launch.get("session_name"):
            try:
                server.call("thread/name/set", {"threadId": thread_id, "name": launch["session_name"]})
            except ShiftError:
                pass  # A name is cosmetic; the nonce identifies the writer.
        server.call("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": kickoff}],
            "approvalPolicy": APPROVAL_POLICY,
            "sandboxPolicy": {"type": "workspaceWrite", "writableRoots": roots, "networkAccess": True},
        })
        # Recovery finds a writer by its recorded first message, so return only once it is durable.
        while nonce not in _first_message(
                server.call("thread/read", {"threadId": thread_id, "includeTurns": True}).get("thread") or {}):
            if time.monotonic() >= server.deadline:
                raise ShiftError(f"Codex thread {thread_id} has not recorded its kickoff yet; rerun to recover it "
                                 "by nonce before confirming any writer")
            time.sleep(0.5)
        return {"session_id": thread_id, "reused": False, "cwd": worktree, "writable_roots": roots}
    finally:
        server.close()
