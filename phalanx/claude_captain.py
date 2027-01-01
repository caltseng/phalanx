"""Set up, start and resume one visible Claude Code Captain.

The Captain's session ID is chosen here and recorded beside its shift config before the terminal
opens, so a rerun finds the same session instead of starting another. Registration stays with the
session itself: this module only reads Captain state from the API.
"""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

from . import claude_code, claude_readiness
from .charter import ShiftError, load_config
from .file_lock import wait_file_lock
from .json_utils import write_json
from .session_links import PREFIX

# Settings that name another runtime's workspace, client or provider account.
OTHER_RUNTIME_SETTINGS = ("session_workspace", "codex_app_server", "account")
# The documented launcher that opens a visible terminal without extra software.
WINDOWS_TERMINAL = ["cmd", "/c", "start", ""]
# The keeper's allowance for a successor that was launched but has not registered yet.
HANDOFF_SECONDS = 10 * 60
HEADLESS = {"-p", "--print", "--bg", "--background"}


def _shift_command(config, source, target):
    """Point the source's `shift_command` at the new config, or derive one from its `work_command`."""
    quoted = f'"{target}"'
    command = config.get("shift_command")
    if command:
        path = r"[\\/]+".join(re.escape(part) for part in re.split(r"[\\/]+", str(source)))
        flags = re.IGNORECASE if os.name == "nt" else 0
        command, count = re.subn(rf"""(?<![^\s"'=])(["']?){path}\1(?![^\s"'])""", lambda _: quoted, command, flags=flags)
        if count:
            return command
    # A wrapper that hides its config path would still use the source's config.
    prefix, _, last = config.get("work_command", "").rstrip().rpartition(" ")
    return f"{prefix} shift --config {quoted}" if prefix and last == "work" else None


def create_config(target, source):
    """Write a Claude Code shift config derived from `source`; never replace an existing file."""
    target, source = Path(target).resolve(), Path(source).resolve()
    config = load_config(source)
    dropped = [key for key in OTHER_RUNTIME_SETTINGS if config.pop(key, None) is not None]
    config["runtime"] = claude_code.RUNTIME
    command = _shift_command(config, source, target)
    config.pop("shift_command", None)
    if command:
        config["shift_command"] = command
    if os.name == "nt":
        config.setdefault("claude_code_terminal", WINDOWS_TERMINAL)
    text = json.dumps(config, indent=2) + "\n"
    try:
        with target.open("x", encoding="utf-8") as file:
            file.write(text)
    except FileExistsError:
        raise ShiftError(f"{target} already exists and was not changed") from None
    return dropped


def _record_path(config_path):
    return config_path.with_name(f"{config_path.stem}.claude-captain.json")


def _read_record(path):
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        uuid.UUID(record["session_id"])
        if not isinstance(record["cwd"], str):
            raise TypeError
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ShiftError(f"Cannot read the Captain session record {path}; inspect it before starting anything, "
                         "because its session may be running") from error
    return record


def _session(session_id):
    """Return this host's transcript summary for one session, wherever it was started."""
    for path in (claude_code.config_dir() / "projects").glob(f"*/{session_id}.jsonl"):
        return claude_code.read_session(path)
    return None


def _claude_process(pid):
    """Whether that process is a Claude Code client. An unanswered check counts as running."""
    command = (["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"] if os.name == "nt"
               else ["ps", "-p", str(pid), "-o", "command="])
    try:
        output = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                errors="replace", timeout=10).stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return True
    return "claude" in output or "node" in output


def _running(session_id):
    """Whether Claude Code lists this session as an open process.

    Claude Code keeps one undocumented record per open client, so a match refuses a second client
    while no match proves nothing.
    """
    for path in (claude_code.config_dir() / "sessions").glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # The client is rewriting or removing it.
        if (isinstance(entry, dict) and entry.get("sessionId") == session_id
                and type(entry.get("pid")) is int and _claude_process(entry["pid"])):
            return True
    return False


def _registrations(api):
    """Claude Code Captain registrations by session ID. The server lists open ones first."""
    prefix, found = PREFIX[claude_code.RUNTIME], {}
    for row in api("/v1/captains?limit=100&view=summary")["captains"]:
        if row["session_ref"].startswith(prefix):
            found.setdefault(row["session_ref"][len(prefix):].lower(), row)
    return found


def _kickoff(command, session_id, parent):
    start = f"phx shift start --session-ref {session_id or '<your native session ID>'}"
    lineage = (f"Your predecessor {parent} has ended." if parent
               else "You have no predecessor, so register without `--parent`.")
    return (f"You are a Phalanx Captain in this visible Claude Code session. In this chat, `phx shift` means "
            f"`{command}`. Run `phx shift prompt captain` and follow First wake; register with "
            f"`{start}{f' --parent {parent}' if parent else ''}`. {lineage} Schedule your wakes with a recurring "
            "`CronCreate` task (`*/5 * * * *`).\n\nOther live Captains, including those on other runtimes, keep "
            "their own registrations, writers and worktrees. Never stop, adopt or change them.\n")


def _resume_text(command):
    return (f"This Phalanx Captain session was resumed. In this chat, `phx shift` means `{command}`. Run "
            "`phx shift status` first. If your registration has ended or has a successor, stop and tell the owner. "
            "If you never registered, follow First wake in `phx shift prompt captain`. Otherwise keep your "
            "registration and don't run `phx shift start` again. Then check `CronList`, recreate your recurring "
            "wake only if it is missing, and run your wake now.\n")


def _prompt(session_id, path):
    # One line without quotes for a shell launcher to mangle; the file holds the exact commands.
    return f"Phalanx Captain session {session_id}. Read {path.as_posix()} and follow it exactly as your instructions."


def _open(config, config_path, record, text, *, resume):
    """Record the request, then open the terminal. A start that never happened leaves no record."""
    session_id, cwd = record["session_id"], record["cwd"]
    client = config.get("claude_code") or ["claude"]
    if HEADLESS & set(client):
        raise ShiftError("Shift config claude_code selects a headless or background mode; a Captain must be visible")
    if not Path(cwd).is_dir():
        raise ShiftError(f"The Captain directory {cwd} does not exist")
    path = _record_path(config_path)
    kickoff = config_path.with_name(f"{config_path.stem}.claude-captain.md")
    previous = path.read_bytes() if path.exists() else None
    kickoff.write_text(text, encoding="utf-8")
    write_json(path, {**record, "requested_at": datetime.now(UTC).isoformat()}, indent=2, newline=True)
    argv = [*client, "--resume" if resume else "--session-id", session_id, _prompt(session_id, kickoff)]
    try:
        started = claude_code.start(argv, cwd, config.get("claude_code_terminal"))
    except ShiftError:
        if previous is None:
            path.unlink()
        else:
            path.write_bytes(previous)
        raise
    return {"status": ("resuming" if resume else "starting") if started else "not_started",
            "session_id": session_id, "cwd": cwd, "argv": argv,
            "next": ("Answer any folder trust prompt in the new terminal. Rerun to see its registration." if started
                     else "Run argv unchanged once in a new visible terminal at cwd, then rerun.")}


def _pending(record, session):
    """Whether the last requested start or resume has not reached the transcript yet."""
    if session is None or not session["last_event_at"]:
        return True
    return datetime.fromisoformat(session["last_event_at"]) < datetime.fromisoformat(record["requested_at"])


def open_captain(api, config, config_path, command, *, cwd=None, resume=False, restart=False):
    """Start, find or resume this host's Claude Code Captain. Other runtimes' Captains are ignored."""
    config_path = Path(config_path).resolve()
    with wait_file_lock(config_path.with_name(f".{config_path.name}.claude-captain.lock"), error=ShiftError):
        return _open_captain(api, config, config_path, command, cwd, resume, restart)


def _open_captain(api, config, config_path, command, cwd, resume, restart):
    record = _read_record(_record_path(config_path))
    registered = _registrations(api)
    recorded = registered.get(record["session_id"]) if record else None
    parent, handing_off = record.get("parent") if record else None, False
    if recorded and recorded["state"] == "ended":
        record = parent = None
    if record is None:
        # A Captain started by hand or by its predecessor counts once its transcript is on this host.
        found = [(session_id, session) for session_id, row in registered.items() if row["state"] != "ended"
                 for session in [_session(session_id)] if session]
        if len(found) > 1:
            return {"status": "ambiguous", "session_ids": [session_id for session_id, _ in found],
                    "next": "Several Claude Code Captains are registered from this host. Hand off or retire all "
                            "but one; nothing was started."}
        if found:
            record = {"session_id": found[0][0], "cwd": found[0][1]["cwd"] or str(Path(cwd or Path.cwd()).resolve())}
        else:
            # The last Captain to end here may be a successor this command never opened, so the record
            # can't name it. The server lists ended Captains by latest heartbeat.
            last = next((row for session_id, row in registered.items()
                         if row["state"] == "ended" and (row is recorded or _session(session_id))), None)
            if last and not last["successors"]:
                parent = last["id"]
                ended = datetime.now(UTC) - datetime.fromisoformat(last["heartbeat_at"])
                handing_off = ended.total_seconds() < HANDOFF_SECONDS

    if record is None and handing_off and not restart:
        return {"status": "pending", "captain_id": parent, "state": "ended",
                "next": "This Captain just ended and its successor may still be starting. Look for it, then rerun "
                        "once it registers or ten minutes after the handoff. Use --restart only after verifying "
                        "that no successor was started."}
    if config.get("claude_code_launch", "terminal") != "terminal" and (record is None or resume):
        kickoff = config_path.with_name(f"{config_path.stem}.claude-captain.md")
        kickoff.write_text(_resume_text(command) if record else _kickoff(command, None, parent), encoding="utf-8")
        return {"status": "not_started", "kickoff": str(kickoff), **({"session_id": record["session_id"]} if record else {}),
                "next": "claude_code_launch uses the desktop app, which only the owner can open. Open "
                        f"{'this session' if record else 'one new session on the Captain directory'} there and ask it "
                        "to read and follow the kickoff file."}
    if record is None:
        if resume:
            raise ShiftError("This host has no open Claude Code Captain to resume; run without --resume to start one")
        record = {"session_id": str(uuid.uuid4()), "cwd": str(Path(cwd or Path.cwd()).resolve()),
                  **({"parent": parent} if parent else {})}
        return _open(config, config_path, record, _kickoff(command, record["session_id"], parent), resume=False)

    session_id, session = record["session_id"], _session(record["session_id"])
    row = registered.get(session_id)
    found = {"session_id": session_id, "cwd": record["cwd"],
             **({"captain_id": row["id"], "state": row["state"], "live": row["live"]} if row else {})}
    if _running(session_id):
        return {"status": "registered" if row else "running", **found,
                "next": "Its session is open on this host; nothing was started."}
    waiting = "requested_at" in record and _pending(record, session)
    if waiting and not restart:
        return {"status": "pending", **found,
                "next": "A terminal was already requested. Look for it and answer any prompt there. Use --restart "
                        "only after verifying that no terminal for this session is open."}
    if session is None:
        if row:
            raise ShiftError(f"Captain {row['id']} is registered but its transcript is not in "
                             f"{claude_code.config_dir()}; use its Claude Code directory or keeper recovery")
        return _open(config, config_path, record, _kickoff(command, session_id, parent), resume=False)
    if not (resume or restart):
        return {"status": "registered" if row else "unregistered", **found,
                "next": "Nothing was started. If its terminal is closed, rerun with --resume."}
    return _open(config, config_path, {"session_id": session_id, "cwd": session["cwd"] or record["cwd"]},
                 _resume_text(command), resume=True)


def open_trust_prompts(config, readiness):
    """Open Claude Code at each folder that still needs the owner's answer. Never answers a prompt.

    Without a configured terminal this opens nothing; the caller still lists the folders.
    """
    client, terminal = config.get("claude_code") or ["claude"], config.get("claude_code_terminal")
    if not terminal:
        return []
    opened = []
    for entry in missing_trust(config, readiness):
        if entry["state"] == "untrusted" and entry["checkout"] not in opened:
            claude_code.start(client[:1], entry["checkout"], terminal)
            opened.append(entry["checkout"])
    return opened


def missing_trust(config, readiness):
    return [{"repository": repository, "checkout": config["repositories"][repository]["checkout"], "state": state}
            for repository, state in readiness.get("repository_trust", {}).items()
            if state != claude_readiness.TRUSTED]
