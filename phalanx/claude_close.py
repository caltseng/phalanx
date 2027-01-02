"""Close the Claude Code sessions of completed writers, and never anything else.

A terminal writer's window gets the same close request as its close button, a background writer is
ended with `claude stop`, and a desktop app session is listed for the Captain, because only a session
in the app can call its archive tool. This module never removes transcripts or worktrees. Any
mismatch or unknown leaves the session open.
"""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
from random import shuffle
import re
import signal
import subprocess
import sys
from time import monotonic, sleep

from . import claude_code
from .api_client import quote_segment as _q
from .charter import ShiftError
from .session_links import PREFIX
from .shift_archive import archive_check, archive_result, archive_status, cleanup_handoff
from .tool_path import find_tool, require_tool

# Long enough for an owner who is reading or replying between turns.
IDLE_SECONDS = 120
# A wake must stay short, so later sessions wait for the next one.
PASS_SECONDS = 40
EXIT_SECONDS = 15
_LIST_WINDOWS = (
    "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "ConvertTo-Json -Compress @(Get-CimInstance Win32_Process | ForEach-Object "
    "{,@([int64]$_.ProcessId,[int64]$_.ParentProcessId,[string]$_.CommandLine)})")

# These can outlive the client whose command they carry.
_WINDOWS_HOST = re.compile(r'(?:"[^"]*[\\/]|[^"\s]*[\\/]|"?)(?:cmd|wt|windowsterminal)(?:\.exe)?(?:"|\s|$)', re.IGNORECASE)


class KeepOpen(Exception):
    """Why this session stays open. `record` also leaves a receipt, for causes that don't pass on their own."""

    def __init__(self, reason, *, record=False):
        super().__init__(reason)
        self.record = record


def _run(argv, timeout=30, **options):
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, text=True,
                          encoding="utf-8", errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options)


def processes():
    """Return every process on this host as {pid: (parent pid, command line)}."""
    try:
        if os.name == "nt":
            shell = Path(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
            result = _run([str(shell), "-NoProfile", "-NonInteractive", "-Command", _LIST_WINDOWS])
            rows = json.loads(result.stdout)
        else:
            result = _run([require_tool("ps"), "-axww", "-o", "pid=,ppid=,command="])
            rows = [(line.split(None, 2) + [""])[:3] for line in result.stdout.splitlines() if line.strip()]
        found = {int(pid): (int(parent), command or "") for pid, parent, command in rows}
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as error:
        raise ShiftError(f"Cannot list this host's processes: {error}") from error
    if result.returncode or os.getpid() not in found:
        raise ShiftError("Cannot list this host's processes completely")
    return found


def client_process(session_id):
    """Return the process ID of the open client started for this session, or None if there is none."""
    named = {pid: parent for pid, (parent, command) in processes().items()
             if session_id in command and not _WINDOWS_HOST.match(command)}
    # A launcher above the client can name the session too.
    return max(named.keys() - named.values(), default=None)


def _clients(session_id):
    """Return Claude Code's own records of open clients for this session."""
    found = []
    for path in (claude_code.config_dir() / "sessions").glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # That client just exited.
        except (OSError, ValueError) as error:
            raise KeepOpen("A Claude Code client record could not be read") from error
        if isinstance(entry, dict) and entry.get("sessionId") == session_id:
            found.append(entry)
    return found


def _transcript(session_id):
    paths = list((claude_code.config_dir() / "projects").glob(f"*/{session_id}.jsonl"))
    if len(paths) != 1:
        raise KeepOpen("No single transcript for this session exists on this host")
    session = claude_code.read_session(paths[0])
    if session is None or not claude_code.NONCE.search(session["first_message"]):
        raise KeepOpen("The session's transcript does not start with a Phalanx writer kickoff")
    return session


def _idle_client(session_id, running, now):
    """Return the one idle client of this session, or None if it has already ended."""
    entries = _clients(session_id)
    naming = {pid for pid, (_, command) in running.items() if session_id in command}
    if not entries:
        if naming:
            raise KeepOpen("A process still names this session, but Claude Code lists no client for it")
        return None
    if len(entries) > 1:
        raise KeepOpen("Claude Code lists more than one client for this session")
    entry = entries[0]
    pid, since = entry.get("pid"), entry.get("statusUpdatedAt")
    if type(pid) is int and pid not in running and not naming:
        return None  # A client that was killed leaves its record behind.
    if type(pid) is not int or pid not in naming:
        raise KeepOpen("The client's process does not match the recorded session")
    if entry.get("status") != "idle" or type(since) not in (int, float):
        raise KeepOpen(f"The session is {entry.get('status') or 'in an unknown state'}, not idle")
    if now.timestamp() - since / 1000 < IDLE_SECONDS:
        raise KeepOpen("The session was active in the last two minutes")
    return entry


def _terminal_processes(session_id, pid, running):
    """The client, what it started, and the launcher processes above it that carry this session's command."""
    allowed = {pid}
    parent = running[pid][0]
    while parent in running and parent not in allowed and session_id in running[parent][1]:
        allowed.add(parent)
        parent = running[parent][0]
    added = {pid}
    while added:
        added = {child for child, (above, _) in running.items() if above in added} - allowed
        allowed |= added
    return allowed


def _close_terminal(session_id, pid, running):
    if os.name != "nt":
        # What a terminal sends when its window closes. Only this client gets it, so other tabs are safe.
        try:
            os.kill(pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        except OSError as error:
            raise KeepOpen("The session's process could not be signalled", record=True) from error
        return
    allowed = _terminal_processes(session_id, pid, running)
    script = Path(__file__).with_name("windows_console.py")
    try:
        result = json.loads(_run([sys.executable, "-I", str(script), str(pid), "--close",
                                  *map(str, sorted(allowed))], timeout=45).stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise KeepOpen("The terminal window could not be inspected") from error
    if not result.get("close_sent"):
        raise KeepOpen(f"Close its terminal by hand: {result.get('reason') or 'the window refused the request'}",
                       record=True)


def _stop_background(session_id, entry, command):
    job = entry.get("jobId")
    if not isinstance(job, str) or len(job) < 8 or not session_id.startswith(job):
        raise KeepOpen("The background session's ID does not match the recorded session")
    client = find_tool(command[0])
    if client is None:
        raise KeepOpen("The claude_code executable was not found, so the background session can't be stopped")
    try:
        # Never `claude rm`: it can delete the worktree.
        result = _run([client, *command[1:], "stop", job], env=claude_code.writer_environment())
    except (OSError, subprocess.SubprocessError) as error:
        raise KeepOpen("`claude stop` did not finish") from error
    if result.returncode:
        raise KeepOpen("`claude stop` failed", record=True)


def _wait_until_closed(session_id):
    deadline = monotonic() + EXIT_SECONDS
    while True:
        sleep(0.5)
        # A launcher that is still open keeps the window open too, such as one waiting for a key.
        if not any(session_id in command for _, command in processes().values()):
            return
        if monotonic() > deadline:
            raise KeepOpen("It was asked to close, but its session or terminal is still open", record=True)


def _close(api, config, charter, row, by, running, now):
    """Close one ended writer's session; raise KeepOpen if it must stay open.

    Returns (receipt reason, None), or (None, what the Captain needs to find and archive it) for a
    desktop app session. Both are None when the archive is already recorded.
    """
    session_id = row["session_id"]
    current = archive_status(api, session_id)
    writers = current["writers"]
    if (current["active"] or len(writers) != 1 or not writers[0]["ended_at"]
            or (writers[0]["id"], writers[0]["execution_id"]) != (row["id"], row["execution_id"])):
        raise KeepOpen("The session still has an active or different writer or Captain binding")
    execution = api(f"/v1/items/{_q(row['item_id'])}")["execution"]
    if execution["id"] != row["execution_id"] or execution["state"]["status"] != "completed":
        raise KeepOpen("Its execution did not complete, or the item was run again")
    session = _transcript(session_id)
    in_app = any(record.get("entrypoint") == "claude-desktop" for record in session["records"])
    entry = _idle_client(session_id, running, now)
    kind = entry and (entry.get("kind"), entry.get("entrypoint"))
    if in_app:
        if entry and entry.get("entrypoint") != "claude-desktop":
            raise KeepOpen("The desktop app's session is also open outside the app")
    elif kind not in (None, ("interactive", "cli"), ("bg", "cli")):
        raise KeepOpen("The session was not started in a terminal or as a background session")
    if in_app and not (session["cwd"] and Path(session["cwd"]).is_dir()):
        # The app may have removed it while archiving. The Captain can confirm that in the app, so don't flag it.
        raise KeepOpen("The app may already have archived this desktop app session: "
                       f"its worktree is absent: {session['cwd']}")
    checked = archive_check(api, config, charter, session_id, by, owner_review=True)
    if checked.get("outcome") == "archived":
        return None, None
    if not checked["can_archive"]:
        raise KeepOpen(checked["reason"], record=True)
    if in_app:
        # The app can remove the session's folder, so it must be the one that was just checked.
        if not claude_code._same_path(session["cwd"], checked.get("worktree")):
            raise KeepOpen("The desktop app session did not run in its item's worktree")
        return None, {"worktree": session["cwd"], "app_session_id": (entry or {}).get("hostSessionId")}
    # The checks above take time, so confirm that nothing started meanwhile.
    running = processes()
    fresh = _idle_client(session_id, running, now)
    if entry is None and fresh is None:
        return "The Claude Code session had already ended; its transcript and worktree are kept", None
    if entry is None or fresh is None or (fresh["pid"], fresh["statusUpdatedAt"]) != (entry["pid"], entry["statusUpdatedAt"]):
        raise KeepOpen("The session changed during its checks")
    if kind[0] == "bg":
        _stop_background(session_id, entry, config.get("claude_code") or ["claude"])
    else:
        _close_terminal(session_id, entry["pid"], running)
    _wait_until_closed(session_id)
    return "Closed the finished Claude Code session; its transcript and worktree are kept", None


def _ended_writers(api, captain_id):
    """Return this Captain's reporting ID and the ended writers of it and its ended predecessors."""
    prefix = PREFIX[claude_code.RUNTIME]
    captain = api(f"/v1/captains/{_q(captain_id)}")
    rows = list(captain["ended_writers"])
    for earlier in cleanup_handoff(api, captain_id)["predecessor_cleanup"]:
        if earlier["state"] == "native_authority_required" and earlier["creator_session"].startswith(prefix):
            rows += earlier["ended_writers"]
    # Sessions that were never blocked go first, then the blocked ones in a new order each time, so
    # stuck ones can't hold up the rest when a pass runs out of time.
    shuffle(rows)
    rows.sort(key=lambda row: bool(row["archive_outcome"]))
    return captain["session_ref"].removeprefix(prefix), rows


def close_finished(api, config, charter, captain_id):
    """Close every eligible writer session.

    Returns what was closed, the desktop app sessions the Captain must archive, and why others stay open.
    """
    by, rows = _ended_writers(api, captain_id)
    result = {"closed": [], "to_archive": [], "kept_open": []}
    if not rows:
        return result
    running, deadline = processes(), monotonic() + PASS_SECONDS
    for position, row in enumerate(rows):
        if monotonic() > deadline:
            result["next_wake"] = len(rows) - position
            break
        session_id = row["session_id"]
        try:
            reason, app = _close(api, config, charter, row, by, running, datetime.now(UTC))
            if app:
                # No receipt yet: the Captain records what its own archive call did.
                result["to_archive"].append({"session_id": session_id, "item_id": row["item_id"], **app})
            if reason:
                archive_result(api, session_id, "archived", reason, by)
                result["closed"].append({"session_id": session_id, "item_id": row["item_id"], "reason": reason})
        except (KeepOpen, ValueError, RuntimeError, OSError) as error:
            reason = str(error)
            # An unchanged receipt is left alone, so it isn't raised again on every wake.
            if getattr(error, "record", False) and reason != row["archive_reason"]:
                archive_result(api, session_id, "blocked", reason, by)
            result["kept_open"].append({"session_id": session_id, "item_id": row["item_id"], "reason": reason})
    return result
