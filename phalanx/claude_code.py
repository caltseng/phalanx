"""Claude Code adapter: path-launched writers identified by local session transcripts.

Claude Code keeps each session as `<config dir>/projects/<encoded cwd>/<session ID>.jsonl`.
A writer's session ID is derived from its writer nonce, so a launch can be recovered by
reading that one transcript instead of guessing. Phalanx never runs a headless Claude Code
process; it starts the visible terminal only through an operator-configured launcher.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

from .charter import ShiftError

RUNTIME = "claude-code"
# Fixed namespace so the same nonce always maps to the same session ID.
_NAMESPACE = uuid.UUID("6f0f3f5e-8a7c-4d0a-9f55-2b3c4d5e6f70")
KICKOFF_FILE = "phalanx-kickoff.md"
# Set by a Claude Code session for its own child processes. Operator settings such as
# CLAUDE_CONFIG_DIR are not listed, so writers keep them.
SESSION_MARKERS = frozenset({
    "AI_AGENT", "CLAUDECODE", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_IN_CLAUDES_TERMINAL", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS", "CLAUDE_EFFORT", "CLAUDE_PID",
})
USAGE_COUNTERS = {
    "input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens",
    "cache_write": "cache_creation_input_tokens",
}


def config_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def session_id_for(nonce):
    return str(uuid.uuid5(_NAMESPACE, nonce))


def project_dir(cwd, home=None):
    # Claude Code replaces every character other than ASCII letters and digits with "-".
    return (Path(home) if home else config_dir()) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def transcript_path(cwd, session_id, home=None):
    return project_dir(cwd, home) / f"{session_id}.jsonl"


def _records(path):
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return None
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # A line being written while we read.
        if isinstance(record, dict):
            records.append(record)
    return records


def _texts(content):
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                yield part["text"]


def _time(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else None


def _same_path(left, right):
    return bool(left and right) and os.path.normcase(os.path.normpath(left)) == os.path.normcase(
        os.path.normpath(right))


def read_session(path, cwd=None):
    """Summarize one transcript: identity, kickoff, timestamps and compactions; None if absent."""
    records = _records(path)
    if records is None:
        return None
    session_id = Path(path).stem
    own = [record for record in records if record.get("sessionId") in (None, session_id)]
    # Later records follow the session's shell into subdirectories; only the launch must match.
    launched = next((record["cwd"] for record in own if record.get("cwd")), None)
    if cwd is not None and launched and not _same_path(launched, cwd):
        raise ShiftError(f"Claude Code session {session_id} ran outside {cwd}")
    first = next((record for record in own if record.get("type") == "user"
                  and not record.get("isSidechain") and not record.get("isMeta")), None)
    message = (first or {}).get("message") or {}
    stamps = [stamp for stamp in (_time(record.get("timestamp")) for record in own) if stamp]
    return {
        "session_id": session_id, "path": str(path),
        "first_message": "\n".join(_texts(message.get("content"))) if isinstance(message, dict) else "",
        "created_at": min(stamps).isoformat() if stamps else None,
        "last_event_at": max(stamps).isoformat() if stamps else None,
        "compaction_count": sum(1 for record in own
                                if record.get("type") == "system" and record.get("subtype") == "compact_boundary"),
        "records": own,
    }


def usage(session, window_start, cutoff):
    """Sum assistant usage inside the window, counting each provider message once."""
    messages = {}
    for record in session["records"]:
        message = record.get("message")
        stamp = _time(record.get("timestamp"))
        if (record.get("type") != "assistant" or not isinstance(message, dict) or stamp is None
                or not window_start <= stamp <= cutoff or not isinstance(message.get("usage"), dict)):
            continue
        # Streaming writes one line per content block with the same message ID.
        key = message.get("id") or record.get("requestId") or record.get("uuid")
        messages[key] = message["usage"]
    tokens = {}
    for field, key in USAGE_COUNTERS.items():
        values = [entry.get(key) for entry in messages.values()]
        if values and all(isinstance(value, int) and not isinstance(value, bool) and value >= 0
                          for value in values):
            tokens[field] = sum(values)
    return tokens, len(messages)


def prompt(nonce):
    # One terminal-safe line: no quotes, newlines or paths for a shell launcher to mangle.
    return (f"Phalanx writer nonce {nonce}. Run git rev-parse --git-path {KICKOFF_FILE} in this "
            "directory, then read that file and follow it exactly as your instructions.")


def writer_launch(launch, *, command=None, home=None):
    """Return the writer's derived session, its transcript state and the argv that starts it."""
    worktree = launch.get("worktree")
    nonce = (launch.get("session_identity") or {}).get("writer_nonce")
    kickoff = launch.get("kickoff")
    if not worktree or not Path(worktree).is_absolute() or not Path(worktree).is_dir():
        raise ShiftError("The launch has no existing absolute item worktree")
    if not nonce or not isinstance(kickoff, str) or nonce not in kickoff:
        raise ShiftError("The launch kickoff must carry its full writer nonce")
    worktree = str(Path(worktree).resolve())
    session_id = session_id_for(nonce)
    session = read_session(transcript_path(worktree, session_id, home), worktree)
    if session is not None and nonce not in session["first_message"]:
        raise ShiftError(f"Claude Code session {session_id} does not carry this writer nonce; inspect it "
                         "before launching anything")
    return {"session_id": session_id, "worktree": worktree, "session": session,
            "argv": [*(command or ["claude"]), "--session-id", session_id, prompt(nonce)]}


def kickoff_path(worktree):
    from .shift import credential_path

    return credential_path(worktree).with_name(KICKOFF_FILE)


def stage_kickoff(worktree, kickoff):
    path = kickoff_path(worktree)
    path.write_text(kickoff, encoding="utf-8")
    return path


def _installed_path():
    """Return the PATH directories Windows gives newly opened programs; empty elsewhere."""
    if os.name != "nt":
        return []
    import winreg

    directories = []
    for root, name in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                       (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, name) as key:
                value = winreg.QueryValueEx(key, "Path")[0]
        except OSError:
            continue  # That scope defines no PATH.
        directories += winreg.ExpandEnvironmentStrings(value).split(os.pathsep)
    return directories


def writer_environment():
    """Return this environment without Captain session markers and with newly installed tools on PATH."""
    environment = {key: value for key, value in os.environ.items() if key not in SESSION_MARKERS}
    path = environment.get("PATH", "")
    known = {os.path.normcase(os.path.normpath(entry)) for entry in path.split(os.pathsep) if entry}
    added = []
    for entry in _installed_path():
        directory = os.path.normcase(os.path.normpath(entry)) if entry else ""
        if directory and directory not in known:
            known.add(directory)
            added.append(entry)
    if added:
        environment["PATH"] = os.pathsep.join([*([path] if path else []), *added])
    return environment


def start(argv, cwd, terminal):
    """Start the visible terminal through the operator's launcher; never a headless process.

    A ShiftError means nothing was started.
    """
    if not terminal:
        return False
    environment = writer_environment()
    # A terminal launcher reports a missing client only in its own window, so check both first.
    found = {}
    for key, command in (("claude_code_terminal", terminal), ("claude_code", argv)):
        found[key] = shutil.which(command[0], path=environment.get("PATH"))
        if found[key] is None:
            raise ShiftError(f"Shift config {key} executable {command[0]!r} was not found on PATH; "
                             "install it or correct the setting")
    try:
        # Windows looks up a bare launcher name on the Captain's PATH, not the writer's.
        subprocess.Popen([found["claude_code_terminal"], *terminal[1:], *argv], cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as error:
        raise ShiftError(f"Cannot start the Claude Code terminal launcher: {error}") from error
    return True


def inventory(directories, home=None):
    """List Claude Code sessions recorded at the given working directories."""
    sessions = []
    for directory in directories:
        folder = project_dir(Path(directory).resolve(), home)
        for path in sorted(folder.glob("*.jsonl")) if folder.is_dir() else ():
            try:
                session = read_session(path, Path(directory).resolve())
            except ShiftError as error:
                sessions.append({"id": path.stem, "cwd": str(Path(directory).resolve()), "error": str(error)})
                continue
            if session is None:
                continue
            match = re.search(r"Phalanx writer nonce ([A-Za-z0-9_-]+)", session["first_message"])
            sessions.append({"id": session["session_id"], "cwd": str(Path(directory).resolve()),
                             "writer_nonce": match.group(1) if match else None,
                             "created_at": session["created_at"], "last_event_at": session["last_event_at"],
                             "compaction_count": session["compaction_count"]})
    return sessions
