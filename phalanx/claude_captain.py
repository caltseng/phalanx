"""Set up, start, resume, hand off and keep one visible Claude Code Captain.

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
from .api_client import quote_segment as _q
from .charter import ShiftError, load_config
from .file_lock import wait_file_lock
from .json_utils import write_json
from .session_links import PREFIX
from .shift import STOP_NOTE, SUCCESSOR_WAKES, successor_status
from .tool_path import find_tool

# Settings that name another runtime's workspace, client or provider account.
OTHER_RUNTIME_SETTINGS = ("session_workspace", "codex_app_server", "account")
# The documented launcher that opens a visible terminal without extra software.
WINDOWS_TERMINAL = ["cmd", "/c", "start", ""]
# The keeper's allowance for a successor that was launched but has not registered yet. The keeper also
# gives a closed session this long, so it never races someone who is reopening it.
HANDOFF_SECONDS = 10 * 60
APP_BACKGROUND = ("Phalanx is a work queue. This session succeeds the Phalanx Captain that is ending its shift; "
                  "the file named in the task holds its full instructions.")
HEADLESS = {"-p", "--print", "--bg", "--background"}
APP_RECOVERY_FLAG = "captain_app_recovery"
APP_RECOVERY_REFUSED = "Claude Desktop could not deliver the recovery turn."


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
    windows = os.name == "nt"
    command = ([find_tool("tasklist.exe"), "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"] if windows
               else ["ps", "-p", str(pid), "-o", "command="])
    if command[0] is None:
        return True
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    # `ps` exits with 1 when the process is gone; `tasklist` exits with 0 and says so.
    if result.returncode not in ((0,) if windows else (0, 1)):
        return True
    output = result.stdout.lower()
    return "claude" in output or "node" in output


def _client(session_id, process=None):
    """Return whether this session's client is "running", "stopped" or "unknown", and its process.

    Claude Code keeps one undocumented record per open client and removes it on a normal exit, so a
    missing record proves nothing. `process` is the client seen earlier: "stopped" needs a known
    client whose process is gone.
    """
    known, reused, unclear = process is not None, False, False
    for path in (claude_code.config_dir() / "sessions").glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):  # Its client may be rewriting it.
            unclear = unclear or not path.stem.isdigit() or _claude_process(int(path.stem))
            continue
        if not isinstance(entry, dict) or type(entry.get("pid")) is not int:
            continue
        current = {"pid": entry["pid"], "start": entry.get("procStart")}
        if entry.get("sessionId") == session_id:
            if _claude_process(entry["pid"]):
                return "running", current
            known = True
        elif process and current["pid"] == process["pid"] and current["start"] != process["start"]:
            reused = True
    # The same client can move to another session, so its live process leaves this one unknown.
    if process and not reused and _claude_process(process["pid"]):
        unclear = True
    return ("stopped" if known and not unclear else "unknown"), None


def _registrations(rows):
    """Claude Code Captain registrations by session ID. The server lists open ones first."""
    prefix, found = PREFIX[claude_code.RUNTIME], {}
    for row in rows:
        if row["session_ref"].startswith(prefix):
            found.setdefault(row["session_ref"][len(prefix):].lower(), row)
    return found


def _seconds_since(stamp):
    return (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds()


def _stopped(row, charter_revision):
    """Whether this Captain left on an owner stop that the current charter still upholds."""
    return bool(row and row["state"] != "active" and row["charter_revision"] == charter_revision
                and (row["handoff_note"] or "").startswith(STOP_NOTE))


def _unless_parent_is_back(parent):
    # A crashed Captain can look live until its declared wake passes, so only a newer heartbeat counts.
    return (f"First run `phx shift status --captain {parent}`. If it already has a successor that hasn't ended, or is `active` with a "
            f"`heartbeat_at` later than {datetime.now(UTC).isoformat()} and no `handoff_note`, don't register: stop and tell the owner.")


# (least `next_wake.minutes`, schedule), slowest first. Claude Code runs every schedule except */5 late
# by up to half its period, so each one must still fire before the server calls the Captain stale.
WAKE_TIMERS = ((60, "*/30 * * * *"), (30, "*/20 * * * *"), (0, "*/5 * * * *"))
WAKE_TIMER_RULE = (
    "Keep exactly one recurring `CronCreate` wake task, starting with `*/5 * * * *`. On each wake, match "
    "its schedule to `next_wake.minutes`: "
    + ", ".join(f"{least} or more `{cron}`" for least, cron in WAKE_TIMERS if least)
    + ", otherwise `*/5 * * * *`. Return to `*/5 * * * *` as soon as `shift wake` calls for it, and in any turn that takes in "
    "new work, launches a writer, starts a handoff or can't complete its wake; slow down only at the end of a wake. To change it, create the new task, confirm it in `CronList`, then "
    "delete the old one; if creation fails, keep the old one. Check `CronList` on every wake: create a missing task "
    "and delete extras. Once your shift has ended and its cleanup is done, delete the task and don't recreate it. Put this paragraph in the task's prompt.")


def _kickoff(command, session_id, parent):
    start = f"phx shift start --session-ref {session_id or '<your native session ID>'}"
    lineage = (f"You replace Captain {parent}. {_unless_parent_is_back(parent)}" if parent
               else "You have no predecessor, so register without `--parent`.")
    return (f"You are a Phalanx Captain in this visible Claude Code session. In this chat, `phx shift` means "
            f"`{command}`. Run `phx shift prompt captain` and follow First wake; register with "
            f"`{start}{f' --parent {parent}' if parent else ''}`. {lineage}\n\n{WAKE_TIMER_RULE}\n\n"
            "Other live Captains, including those on other runtimes, keep "
            "their own registrations, writers and worktrees. Never stop, adopt or change them.\n")


def _handoff_kickoff(kickoff, session_id):
    """Complete the `shift handoff` kickoff with what only a Claude Code successor needs."""
    identity = (f"Your native session ID is {session_id}." if session_id
                else "Your native session ID is the value of CLAUDE_CODE_SESSION_ID.")
    return (f"{identity} Before you register, schedule your own wakes as described below. "
            "Then check your predecessor with `phx shift status --captain <its Captain ID>`: if it "
            "already has another successor that hasn't ended, don't register; stop and tell the owner.\n\n"
            f"{WAKE_TIMER_RULE}\n\n"
            + (kickoff.replace("<your native session ID>", session_id) if session_id else kickoff))


def _resume_text(command, parent=None):
    lineage = f", and register with `--parent {parent}`. {_unless_parent_is_back(parent)}" if parent else "."
    return (f"This Phalanx Captain session was resumed. In this chat, `phx shift` means `{command}`. Run "
            "`phx shift status` first. If your registration has ended, or has a successor and no `handoff_note`, stop and "
            "tell the owner. "
            f"If you never registered, follow First wake in `phx shift prompt captain`{lineage} If you did register, keep your "
            "registration and don't run `phx shift start` again. Then check `CronList`, restore your "
            "recurring wake as described below, and run your wake now. If you are `ending`, finish *Ending a shift*.\n\n"
            f"{WAKE_TIMER_RULE}\n")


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
    argv = [*claude_code.without_browser([*client, "--resume" if resume else "--session-id", session_id]),
            _prompt(session_id, kickoff)]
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


def _offer_app_start(config_path, record, text, title):
    """Record the request and return the exact arguments for the app's own session tool."""
    kickoff = config_path.with_name(f"{config_path.stem}.claude-captain.md")
    kickoff.write_text(text, encoding="utf-8")
    write_json(_record_path(config_path), {**record, "app": True, "requested_at": datetime.now(UTC).isoformat()},
               indent=2, newline=True)
    return {"status": "not_started", "cwd": record["cwd"],
            "start_session": {"initiation": "user_asked", "context": "fresh", "title": title[:claude_code.APP_TITLE_LIMIT],
                              "prompt": f"Phalanx Captain launch {record['session_id']}. Read {kickoff.as_posix()} "
                                        "and follow it exactly as your instructions.",
                              "background": APP_BACKGROUND, "cwd": record["cwd"], "use_worktree": False},
            "next": "Call start_session once with these arguments, then rerun. If the app refuses, rerun with "
                    "--refused and its exact text."}


def _took_over(successor, predecessor, charter_revision):
    """Whether this ended successor had replaced its predecessor, or left on an owner stop that still holds.

    Wakes on trial don't count once the predecessor has outlived it.
    """
    return bool(successor["successors"] or _stopped(successor, charter_revision)
                or successor["wake_count"] >= SUCCESSOR_WAKES and not successor.get("launch_blocker")
                and datetime.fromisoformat(successor["heartbeat_at"])
                > datetime.fromisoformat(predecessor["heartbeat_at"]))


def _replaced(row, rows, charter_revision):
    """Whether another Captain took this one's place, or is open and proving that it can.

    A Captain that began a handoff stays on shift when its successor ended without taking over. Only a
    successor whose predecessor went stale takes over from an `active` one, so a live one is still on shift.
    """
    if row["state"] == "active" and row.get("handoff_note"):
        successors = [other for other in rows if other.get("parent_id") == row["id"]]
        return any(other["state"] != "ended" or not row["live"] and _took_over(other, row, charter_revision)
                   for other in successors)
    return bool(row["successors"])


def _stranded_predecessor(record, registered, rows, charter_revision):
    """Return the record of a retiring Captain that went stale before its recorded successor registered.

    It was still on shift, so it is recovered first. Its record keeps the successor's start, so a
    later handoff check finds that start instead of opening another. Only a start that the handoff
    requested counts: the keeper starts a replacement because this Captain could not be resumed.
    """
    if not record or not record.get("handoff") or record["session_id"] in registered:
        return None
    for session_id, row in registered.items():
        if (row["id"] == record.get("parent") and row["state"] == "active" and row.get("handoff_note")
                and not row["live"] and not _replaced(row, rows, charter_revision)):
            session = _session(session_id)
            if session is None or _client(record["session_id"], record.get("process"))[0] == "running":
                return None
            known = record.get("predecessor") or {}
            return {"session_id": session_id, "cwd": session["cwd"] or known.get("cwd") or record["cwd"],
                    **({"process": known["process"]} if known.get("process") else {}), "successor": record}
    return None


def _came_back(row, record):
    """Whether the Captain that this recorded start replaces is coordinating again.

    One with a handoff note never left: it stays on shift while this start is on trial.
    """
    if row["state"] != "active" or row["handoff_note"]:
        return False
    session_id = row["session_ref"].removeprefix(PREFIX[claude_code.RUNTIME]).lower()
    return (_client(session_id)[0] == "running"
            or datetime.fromisoformat(row["heartbeat_at"]) > datetime.fromisoformat(record["requested_at"]))


def _keep_app(api, config, record_path, record, registered, rows, charter_revision, app_refused):
    """Observe the app Captain. Only the app or its owner can send a turn to it."""
    record = _stranded_predecessor(record, registered, rows, charter_revision) or record
    recorded_id = record and record["session_id"]
    local = [(session_id, row, session) for session_id, row in registered.items()
             for session in [_session(session_id)] if session_id == recorded_id or session]
    candidates = [(session_id, row, session) for session_id, row, session in local
                  if row["state"] != "ended" and not _replaced(row, rows, charter_revision)]
    # A recorded app handoff without its registration may still be waiting for trust.
    pending = (record and recorded_id not in registered
               and not any(row["id"] == record.get("parent") and _replaced(row, rows, charter_revision)
                           for row in rows))
    if len(candidates) > 1 or pending:
        return {"status": "pending", "next": "Verify the existing app sessions before recovering a Captain."}

    local_ids = {row["id"] for _, row, _ in local}
    notices = {flag["captain_id"]: flag["reason"] for flag in api("/v1/flags")["flags"]
               if flag["kind"] == APP_RECOVERY_FLAG and flag["captain_id"] in local_ids} if local_ids else set()
    for _, row, _ in local:
        if row["id"] in notices and (row["live"] or row["state"] == "ended" or _replaced(row, rows, charter_revision)
                                     or _stopped(row, charter_revision)):
            api("/v1/flags/clear", {"kind": APP_RECOVERY_FLAG, "captain_id": row["id"]}, method="POST")
            del notices[row["id"]]
    if not candidates:
        return {"status": "nothing_to_keep", "next": "No existing app Captain on this host to recover."}

    (session_id, row, session), = candidates
    captain_id = row["id"]
    found = {"status": "registered", "session_id": session_id, "captain_id": captain_id, "live": row["live"]}
    if _stopped(row, charter_revision) or any(other["live"] and other["id"] != captain_id for other in rows):
        return found
    current = record if session_id == recorded_id else {"session_id": session_id, "cwd": session["cwd"] or ""}
    client, process = _client(session_id, current.get("process"))
    if client == "running" and process != current.get("process"):
        write_json(record_path, {**current, "process": process}, indent=2, newline=True)
    last_event = session and session["last_event_at"]
    if row["live"] or (last_event and _seconds_since(last_event) < HANDOFF_SECONDS):
        return found
    if app_refused is not None and tuple(app_refused) != (captain_id, row["heartbeat_at"]):
        return found

    binding = config.get("claude_code_app_captain") or {}
    if not isinstance(binding, dict):
        raise ShiftError("Shift config claude_code_app_captain must be an object")
    app_session = binding.get("app_session") if binding.get("session_id") == session_id else None
    app_link = binding.get("app_link") if app_session else None
    if any(value is not None and not isinstance(value, str) for value in (app_session, app_link)):
        raise ShiftError("The Claude Captain app session and link must be text")
    link = claude_code.app_link(app_session, app_link)
    if app_session:
        found["app_session"] = app_session
        if link:
            found["app_link"] = link

    message = (f"Check `phx shift status --captain {captain_id}` using this session's shift config. "
               "If the API is unavailable, the shift has ended, an owner stop applies, a successor exists while you have no "
               "`handoff_note`, or you're waiting for approval or already working, stop this recovery turn. Otherwise keep "
               "this Captain registration and its writer bindings. Check CronList, keep exactly one recurring "
               "wake (create `*/5 * * * *` if none is left), and run the wake now. If ending, finish the existing handoff.")
    if (app_session and app_refused is None and captain_id not in notices
            and (client == "running" or (client == "unknown" and last_event))):
        return {**found, "wake_candidate": {"heartbeat_at": row["heartbeat_at"], "message": message}}
    if client != "stopped" and (not app_session or app_refused is None and captain_id not in notices):
        return {**found, "next": "Check the exact session and its app binding in Claude Desktop."}

    notice = notices.get(captain_id)
    if notice is None or (app_refused and notice != APP_RECOVERY_REFUSED):
        target = f"session UUID {session_id}, shown in /status"
        if app_session:
            target = f"{app_session}, session UUID {session_id}"
        if link:
            target += f", {link}"
        api("/v1/flags", {"kind": APP_RECOVERY_FLAG, "captain_id": captain_id, "notify_owner": True,
                         "reason": (APP_RECOVERY_REFUSED if app_refused
                                    else "The Claude Desktop Captain client stopped and missed its wake."),
                         "recovery": f"Open the existing Code session in Claude Desktop ({target}). Send: {message}"},
            method="PUT")
    if client == "stopped" and app_session and not app_refused and notice != APP_RECOVERY_REFUSED:
        return {**found, "status": "owner_action",
                "reopen_candidate": {"heartbeat_at": row["heartbeat_at"], "message": message}}
    return {**found, "status": "owner_action"}


def open_captain(api, config, config_path, command, *, cwd=None, resume=False, restart=False, keeper=False,
                 handoff=None, refused=None, charter_revision=None, app_refused=None):
    """Start, find, resume, succeed or keep this host's Claude Code Captain.

    Other runtimes' Captains are never changed. A keeper opens a terminal only on proof of session loss.
    """
    config_path = Path(config_path).resolve()
    with wait_file_lock(config_path.with_name(f".{config_path.name}.claude-captain.lock"), error=ShiftError):
        return _open_captain(api, config, config_path, command, cwd, resume, restart, keeper, handoff, refused,
                             charter_revision, app_refused)


def _open_captain(api, config, config_path, command, cwd, resume, restart, keeper, handoff, refused, charter_revision,
                  app_refused):
    mode = config.get("claude_code_launch", "terminal")
    in_app = mode == "app" or mode == "app-or-terminal" and not (keeper or refused)
    if keeper and not in_app and not config.get("claude_code_terminal"):
        raise ShiftError("The keeper needs claude_code_terminal to open a visible terminal")
    record_path = _record_path(config_path)
    record = _read_record(record_path)
    rows = api("/v1/captains?limit=100&view=summary")["captains"]
    registered = _registrations(rows)
    if keeper and in_app:
        return _keep_app(api, config, record_path, record, registered, rows, charter_revision, app_refused)

    def stopped(captain_id):
        return _stopped(next((row for row in rows if row["id"] == captain_id), None), charter_revision)

    def begin(parent, directory, kickoff=None, title=None):
        """Start one new session. Its record makes every rerun find it instead of starting another."""
        new = {"session_id": str(uuid.uuid4()), "cwd": str(Path(directory).resolve()),
               **({"parent": parent} if parent else {}),
               # Kept so that the keeper can still prove what happened to a Captain that stays on shift.
               **({"handoff": True} if handoff else {}), **({"predecessor": retiring} if handoff and retiring else {}),
               # The owner started this one after the stop, so the keeper recovers it like any other.
               **({"after_stop": True} if not (keeper or handoff) and stopped(parent) else {})}
        if in_app:
            return _offer_app_start(config_path, new, _handoff_kickoff(kickoff, None), title)
        text = (_handoff_kickoff(kickoff, new["session_id"]) if kickoff
                else _kickoff(command, new["session_id"], parent))
        return _open(config, config_path, new, text, resume=False)

    retiring = None  # What this host knows about the Captain that is handing off.
    if handoff:
        parent, kickoff, title = handoff["captain"]["id"], handoff["kickoff"], handoff["session_name"]
        predecessor = api(f"/v1/captains/{_q(parent)}")
        if record and record.get("successor", {}).get("parent") == parent:
            # The keeper recovered this Captain while that start was waiting.
            record = {**record["successor"],
                      "predecessor": {key: record[key] for key in ("session_id", "cwd", "process") if key in record}}
        if record and record.get("parent") == parent:
            retiring = record.get("predecessor")
        elif record and registered.get(record["session_id"], {}).get("id") == parent:
            retiring = {key: record[key] for key in ("session_id", "cwd", "process") if key in record}
        if record and record.get("parent") == parent and not record.get("handoff"):
            # This Captain is back at work, so the keeper recovers it first again.
            record = {**record, "handoff": True}
            write_json(record_path, record, indent=2, newline=True)
        if predecessor["successors"]:
            checked = successor_status(api, predecessor)
            begun = record and record.get("parent") == parent and record["session_id"] not in registered
            if begun and record.get("app") and checked["status"] == "ended":
                # The app chose its own session ID, so only time tells this start from the one that ended.
                begun = all(datetime.fromisoformat(row["heartbeat_at"]) < datetime.fromisoformat(record["requested_at"])
                            for row in rows if row["id"] in predecessor["successors"])
            if checked["status"] != "ended" or not (begun or restart):
                return checked
            if not begun:
                # Only the owner repeats a failed handoff, after giving the next successor what it lacked.
                record = None
        if predecessor["state"] == "active" and not predecessor["handoff_note"]:
            raise ShiftError(f"Captain {parent} is still active; run `shift handoff` before starting its successor")
        if not record or record.get("parent") != parent:
            if refused:
                raise ShiftError("--refused needs the start_session arguments this command returned first")
            session = _session(predecessor["session_ref"].removeprefix(PREFIX[claude_code.RUNTIME]).lower())
            return begin(parent, cwd or session and session["cwd"] or Path.cwd(), kickoff, title)
        if record.get("app"):
            if refused and in_app:
                return {"status": "waiting", "next": "The app started nothing. Stay on shift and keep your wakes. When "
                        "the owner next messages this Captain, rerun with --restart and call start_session during that "
                        "turn. To allow unattended handoffs the owner can set claude_code_launch to app-or-terminal."}
            if refused or restart:
                return begin(parent, record["cwd"], kickoff, title)
    else:
        recorded = registered.get(record["session_id"]) if record else None
        parent, handing_off, last = record.get("parent") if record else None, False, None
        if recorded and (recorded["state"] == "ended" or _replaced(recorded, rows, charter_revision)):
            record = parent = None
        if keeper and record and not recorded and not record.get("after_stop") and stopped(parent):
            predecessor = next(row for row in rows if row["id"] == parent)
            held = {"session_id": record["session_id"], "cwd": record["cwd"], "captain_id": parent}
            why = f"Captain {parent} left a `Stop condition met:` note, so its unregistered successor is not recovered."
            if not predecessor["successors"]:
                # The record is the only pointer to an open session, and an `ending` Captain may still
                # check it, so dropping it then could let another terminal open.
                if _client(record["session_id"], record.get("process"))[0] == "running":
                    return {"status": "running", **held, "next": f"{why} Its session is still open; close it. The "
                            "record is dropped once it closes."}
                if predecessor["state"] != "ended":
                    return {"status": "nothing_to_keep", **held,
                            "next": f"{why} Its record is dropped once that Captain has ended."}
                record_path.unlink()
                return {"status": "nothing_to_keep", **held,
                        "next": f"{why} Its record was dropped; close its terminal if one is still open."}
        stranded = _stranded_predecessor(record, registered, rows, charter_revision) if keeper or resume else None
        if stranded:
            record, recorded, parent = stranded, registered[stranded["session_id"]], None
        # A Captain started by hand or by its predecessor counts once its transcript is on this host. One
        # that already has a successor was replaced, and so was the recorded start's own predecessor.
        if record is None or not recorded and _client(record["session_id"], record.get("process"))[0] != "running":
            replaced = next((row for row in rows if row["id"] == parent), None)
            if replaced and (_replaced(replaced, rows, charter_revision) or _came_back(replaced, record)):
                record = parent = None  # That start is obsolete; its predecessor is found again if it came back.
            found = [(session_id, session) for session_id, row in registered.items()
                     if row["state"] != "ended" and not _replaced(row, rows, charter_revision) and row["id"] != parent
                     for session in [_session(session_id)] if session]
            if len(found) > 1:
                return {"status": "ambiguous", "session_ids": [session_id for session_id, _ in found],
                        "next": "Several Claude Code Captains are registered from this host. Hand off or retire all "
                                "but one; nothing was started."}
            if found:
                # --restart repeats only the recorded start, which this registered Captain supersedes.
                restart, parent = False, None
                record = {"session_id": found[0][0],
                          "cwd": found[0][1]["cwd"] or str(Path(cwd or Path.cwd()).resolve())}
        if record is None:
            # The last Captain to leave may be a successor this command never opened, so the record
            # can't name it.
            last = max((row for session_id, row in registered.items()
                        if (row["state"] == "ended" or _replaced(row, rows, charter_revision))
                        and (row is recorded or _session(session_id))),
                       key=lambda row: datetime.fromisoformat(row["heartbeat_at"]), default=None)
            if last and not last["successors"]:
                parent = last["id"]
                handing_off = _seconds_since(last["heartbeat_at"]) < HANDOFF_SECONDS

        if record is None and handing_off and not restart:
            return {"status": "pending", "captain_id": parent, "state": "ended",
                    "next": "This Captain just ended and its successor may still be starting. Look for it, then rerun "
                            "once it registers or ten minutes after the handoff. Use --restart only after verifying "
                            "that no successor was started."}
        if record is None and keeper:
            if not parent or any(row["live"] for row in rows) or stopped(parent):
                return {"status": "nothing_to_keep",
                        "next": "No Claude Code Captain on this host needs recovery; nothing was started."}
            session = _session(last["session_ref"].removeprefix(PREFIX[claude_code.RUNTIME]).lower())
            cwd = session and session["cwd"] or cwd
        if record and (restart or resume) and stopped(parent):
            record = {**record, "after_stop": True}

    def owner_opens(text, session_id=None):
        kickoff = config_path.with_name(f"{config_path.stem}.claude-captain.md")
        kickoff.write_text(text, encoding="utf-8")
        return {"status": "not_started", "kickoff": str(kickoff), **({"session_id": session_id} if session_id else {}),
                "next": "claude_code_launch uses the desktop app, which only the owner can open. Open "
                        f"{'this session' if session_id else 'one new session on the Captain directory'} there and ask "
                        "it to read and follow the kickoff file."}

    if in_app and resume:
        return owner_opens(_resume_text(command, parent) if record else _kickoff(command, None, parent),
                           record and record["session_id"])
    if record is None:
        if in_app:
            return owner_opens(_kickoff(command, None, parent))
        if resume:
            raise ShiftError("This host has no open Claude Code Captain to resume; run without --resume to start one")
        return begin(parent, cwd or Path.cwd())

    session_id, session = record["session_id"], _session(record["session_id"])
    row = registered.get(session_id)
    found = {"session_id": session_id, "cwd": record["cwd"],
             **({"captain_id": row["id"], "state": row["state"], "live": row["live"]} if row else {})}
    client, process = _client(session_id, record.get("process"))
    if client == "running":
        if process != record.get("process"):
            # Remembered so that a later pass can prove this client is gone.
            write_json(record_path, {**record, "process": process}, indent=2, newline=True)
        return {"status": "registered" if row else "running", **found,
                "next": "Its session is open on this host; nothing was started."}
    waiting = "requested_at" in record and _pending(record, session)
    if keeper:
        overdue = waiting and _seconds_since(record["requested_at"]) >= HANDOFF_SECONDS
        directory = session and session["cwd"] or record["cwd"]
        quiet_since = session["last_event_at"] if session and session["last_event_at"] else row and row["heartbeat_at"]
        if overdue and not row and session is None and client == "stopped" and not record.get("relaunched"):
            # That start opened and closed without recording anything. Repeat it once: its dead client's
            # record can outlive it, so a second repeat could not tell a new terminal from a closed one.
            restart = True
        elif not waiting and (client != "stopped" or quiet_since and _seconds_since(quiet_since) < HANDOFF_SECONDS):
            return {"status": "registered" if row else "unregistered", **found,
                    "next": "Its session closed moments ago; a later pass recovers it." if client == "stopped" else
                            "Phalanx can't prove that its session stopped, so nothing was started. If its terminal is "
                            "closed, rerun with --resume."}
        elif row and (overdue and (session or client == "stopped")
                      or not waiting and (session is None or not Path(directory).is_dir())):
            if stopped(row["id"]):
                return {"status": "registered", **found,
                        "next": "This Captain was ending on a `Stop condition met:` note, so it is not replaced."}
            if record.get("successor"):
                # Its successor's start may still be waiting for the owner, so go back to that start instead
                # of adding another. Without `handoff`, no later pass tries this Captain again first.
                start = {key: value for key, value in record["successor"].items() if key != "handoff"}
                if not Path(start["cwd"]).is_dir():
                    start["cwd"] = str(Path(cwd or Path.cwd()).resolve())
                write_json(record_path, start, indent=2, newline=True)
                return {"status": "pending", "session_id": start["session_id"], "cwd": start["cwd"],
                        "next": f"Captain {row['id']} did not come back, and its successor was already requested. "
                                "Look for that start and answer any prompt there."}
            return begin(row["id"], directory if Path(directory).is_dir() else cwd or Path.cwd())
        elif not waiting:
            resume = True
    if waiting and not restart:
        return {"status": "pending", **found,
                "next": "A start was already requested. Look for it and answer any prompt there. Use --restart "
                        "only after verifying that no terminal or app session for it is open."}
    if session and not (resume or restart and waiting):  # --restart repeats only a pending request.
        return {"status": "registered" if row else "unregistered", **found,
                "next": "Nothing was started. If its terminal is closed, rerun with --resume."}
    if session is None and row:
        raise ShiftError(f"Captain {row['id']} is registered but its transcript is not in "
                         f"{claude_code.config_dir()}; use its Claude Code directory or keeper recovery")
    if in_app and not handoff:
        return (owner_opens(_resume_text(command, None if row else parent), session_id) if session
                else owner_opens(_kickoff(command, None, parent)))
    if session is None:
        again = {key: record[key] for key in ("session_id", "cwd", "parent", "after_stop", "handoff", "predecessor")
                 if key in record}
        return _open(config, config_path, {**again, **({"relaunched": True} if keeper else {})},
                     _handoff_kickoff(handoff["kickoff"], session_id) if handoff
                     else _kickoff(command, session_id, parent), resume=False)
    return _open(config, config_path, {"session_id": session_id, "cwd": session["cwd"] or record["cwd"],
                                       **{key: record[key] for key in ("successor", "handoff", "predecessor") if key in record},
                                       **({"parent": parent} if parent and not row else {}),
                                       **({"after_stop": True} if record.get("after_stop") and not row else {})},
                 _resume_text(command, None if row else parent), resume=True)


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
