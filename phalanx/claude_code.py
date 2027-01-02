"""Claude Code adapter: path-launched writers identified by local session transcripts.

Claude Code keeps each session as `<config dir>/projects/<encoded cwd>/<session ID>.jsonl`.
A writer's session ID is derived from its writer nonce, so a launch can be recovered by
reading that one transcript instead of guessing. The desktop app assigns its own session IDs, so
an app writer is found by its exact nonce among the transcripts at the item worktree. So is a
background writer, because `claude --bg` ignores `--session-id`. Phalanx never runs a headless
(`--print`) process; it starts the visible terminal only through an operator-configured launcher,
returns the arguments of the app's session tool to the Captain, and starts a background session,
which the owner opens from `claude agents`, only if the owner selected that.
"""

from datetime import datetime
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from .charter import ShiftError
from .session_links import NATIVE_ID
from .tool_path import find_tool, tool_environment

RUNTIME = "claude-code"
# Fixed namespace so the same nonce always maps to the same session ID.
_NAMESPACE = uuid.UUID("6f0f3f5e-8a7c-4d0a-9f55-2b3c4d5e6f70")
KICKOFF_FILE = "phalanx-kickoff.md"
# Holds the nonce whose terminal fallback was started after the app refused it.
FALLBACK_FILE = "phalanx-terminal-fallback"
NONCE = re.compile(r"Phalanx writer nonce ([A-Za-z0-9_-]+)")
# The desktop app's own session ID and the link its session list reports. Neither is the transcript ID.
APP_SESSION = re.compile(f"local_{NATIVE_ID}")
APP_LINK = re.compile(rf"claude://claude\.ai/(?:[A-Za-z0-9_-]+/)*(local_{NATIVE_ID})")
APP_TITLE_LIMIT = 59
# The claude_code_launch choices that start writers with the app's session tool.
APP_LAUNCH = ("app", "app-or-terminal")
# Claude Code itself waits about two minutes for a slow background service.
BACKGROUND_TIMEOUT_SECONDS = 150
BACKGROUND_ID = re.compile(r"claude attach ([0-9a-f]+)")
APP_BACKGROUND = (
    "Phalanx is a work queue. This session is the writer for one Phalanx work item, and its folder is the Git "
    "worktree that Phalanx already prepared for that item. The writer's full instructions are staged in the "
    "worktree's Git directory; the task says how to read them.")
# Set by a Claude Code session for its own child processes. Operator settings such as
# CLAUDE_CONFIG_DIR are not listed, so writers keep them.
SESSION_MARKERS = frozenset({
    "AI_AGENT", "CLAUDECODE", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_IN_CLAUDES_TERMINAL",
    "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_SESSION_ID",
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
        # A character being written while we read must not hide the records before it.
        lines = Path(path).read_text(encoding="utf-8-sig", errors="replace").splitlines()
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
        "session_id": session_id, "path": str(path), "cwd": launched,
        "first_message": "\n".join(_texts(message.get("content"))) if isinstance(message, dict) else "",
        "created_at": min(stamps).isoformat() if stamps else None,
        "last_event_at": max(stamps).isoformat() if stamps else None,
        "compaction_count": sum(1 for record in own
                                if record.get("type") == "system" and record.get("subtype") == "compact_boundary"),
        "records": own,
    }


def read_subagents(session, window_start, cutoff):
    """Return each readable subagent transcript's records, and how many transcripts are missing or unreadable."""
    folder = Path(session["path"]).with_suffix("") / "subagents"
    expected = {path.name.removesuffix(".meta.json") for path in folder.rglob("agent-*.meta.json")}
    found = {}
    for path in sorted(folder.rglob("agent-*.jsonl")):
        expected.add(path.stem)
        try:
            records = [record for record in _records(path) or ()
                       if record.get("sessionId") in (None, session["session_id"])]
        except OSError:
            continue
        if records:
            found[path.stem] = records
    for record in itertools.chain(session["records"], *found.values()):
        # The launching session records the subagent's ID with its tool result.
        result, stamp = record.get("toolUseResult"), _time(record.get("timestamp"))
        if (isinstance(result, dict) and isinstance(result.get("agentId"), str)
                and stamp is not None and window_start <= stamp <= cutoff):
            expected.add(f"agent-{result['agentId']}")
    return list(found.values()), len(expected - found.keys())


def _pricing(entry):
    """Name the published price class of one request; the server's price table holds the amounts."""
    if (entry.get("speed") not in (None, "standard") or entry.get("service_tier") not in (None, "standard")
            or entry.get("inference_geo") not in (None, "", "global", "not_available")):
        return "other"
    prompt_tokens = [_count(entry.get(USAGE_COUNTERS[field])) or 0 for field in ("input", "cache_read", "cache_write")]
    return "over_100k" if sum(prompt_tokens) > 100_000 else "standard"


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _reasoning(entry):
    details = entry.get("output_tokens_details")
    return _count(details.get("thinking_tokens")) if isinstance(details, dict) else None


def _hour_cache_write(entry):
    """Return the cache write with a one-hour lifetime, or None when the lifetime split is not recorded."""
    written, split = _count(entry.get(USAGE_COUNTERS["cache_write"])), entry.get("cache_creation")
    if written == 0:
        return 0
    if written is None or not isinstance(split, dict):
        return None
    hour, minutes = (_count(split.get(f"ephemeral_{lifetime}_input_tokens", 0)) for lifetime in ("1h", "5m"))
    return hour if None not in (hour, minutes) and hour + minutes == written else None


def _sum(values):
    """Sum counters only when every message recorded one."""
    values = list(values)
    return sum(values) if values and None not in values else None


def _tokens(entries):
    tokens = {field: _sum(_count(entry.get(key)) for entry in entries) for field, key in USAGE_COUNTERS.items()}
    # Reasoning is already part of output, so the total never adds it.
    tokens["total"] = _sum(tokens.values())
    tokens["reasoning"] = _sum(map(_reasoning, entries))
    return {field: value for field, value in tokens.items() if value is not None}


def usage(session, window_start, cutoff):
    """Sum main-session and subagent usage inside the window, counting each provider message once.

    Returns only numbers and model names: `tokens`, `messages`, `model_usage` and `subagents`.
    """
    transcripts, missing = read_subagents(session, window_start, cutoff)
    messages, included = {}, 0
    for agent, records in [("main", session["records"]), *(("subagent", records) for records in transcripts)]:
        found = {}
        for record in records:
            message = record.get("message")
            stamp = _time(record.get("timestamp"))
            if (record.get("type") != "assistant" or not isinstance(message, dict) or stamp is None
                    or not window_start <= stamp <= cutoff or not isinstance(message.get("usage"), dict)
                    or message.get("model") == "<synthetic>"):  # A local notice, not a provider message.
                continue
            # Streaming writes one line per content block with the same message ID.
            key = message.get("id") or record.get("requestId") or record.get("uuid")
            model = message.get("model")
            found[key] = ("subagent" if record.get("isSidechain") else agent,
                          model if isinstance(model, str) and model.strip() else None, message["usage"])
        included += agent == "subagent" and bool(found)
        # A subagent transcript can repeat messages it inherited from its parent.
        messages = {**found, **messages}
    groups = {}
    for agent, model, entry in messages.values():
        groups.setdefault((agent, model or "", _pricing(entry)), []).append(entry)
    model_usage = []
    for (agent, model, pricing), entries in sorted(groups.items()):
        row = {"agent": agent, "model": model or None, "pricing": pricing, "messages": len(entries),
               "tokens": _tokens(entries)}
        hour = _sum(map(_hour_cache_write, entries))
        if hour is not None:
            row["cache_write_1h"] = hour
        model_usage.append(row)
    return {"tokens": _tokens([entry for _, _, entry in messages.values()]), "messages": len(messages),
            "model_usage": model_usage, "subagents": {"included": included, "missing": missing}}


def prompt(nonce):
    # One terminal-safe line: no quotes, newlines or paths for a shell launcher to mangle.
    return (f"Phalanx writer nonce {nonce}. Run git rev-parse --git-path {KICKOFF_FILE} in this "
            "directory, then read that file and follow it exactly as your instructions.")


def _carrying(worktree, nonce, home=None):
    """Return the sessions at the worktree that were started with this nonce, and any still starting."""
    started, starting = [], []
    folder = project_dir(worktree, home)
    for path in sorted(folder.glob("*.jsonl")) if folder.is_dir() else ():
        try:
            session = read_session(path)
        except OSError as error:
            raise ShiftError(f"Cannot read the Claude Code transcript {path}, so this writer may already have a "
                             f"session; make it readable and rerun: {error}") from error
        if session is None:
            continue
        if nonce in NONCE.findall(session["first_message"]):
            started.append(read_session(path, worktree))  # Refuses a session that ran elsewhere.
        elif not session["first_message"] and nonce in json.dumps(session["records"]):
            starting.append(session["session_id"])  # The app queues the prompt before recording it.
    return started, starting


def without_browser(command):
    """Keep the owner's browser out of Phalanx sessions, which also skips Claude Code's startup question about it.

    The owner's own --chrome in claude_code wins. This declines browser tools for one session only.
    """
    return command if {"--chrome", "--no-chrome"} & set(command) else [*command, "--no-chrome"]


def writer_launch(launch, *, command=None, mode="terminal", home=None):
    """Return the writer's transcript state and the terminal argv and app arguments that start it.

    `session` is the one session that carries the nonce. `unclear` says why there is no single answer.
    """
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
    unclear = None
    if session is None or mode != "terminal":
        started, starting = _carrying(worktree, nonce, home)
        session = started[0] if len(started) == 1 and not starting else None
        if len(started) + len(starting) > 1:
            unclear = ("More than one Claude Code session carries this writer nonce: "
                       f"{', '.join([*(entry['session_id'] for entry in started), *starting])}. Keep one, stop the "
                       "others and have the owner decide if both did work; never start another")
        elif starting:
            unclear = (f"Claude Code session {starting[0]} has this writer nonce queued but has not recorded its "
                       "first message; open it, answer any prompt there, then rerun")
    title = launch.get("session_name") or "Phalanx writer"
    client = without_browser(command or ["claude"])
    # `initiation` says who wants the task: the owner told this Captain to start writers as sessions.
    # The app decides separately whether the current turn may start one.
    return {"session_id": session["session_id"] if session else session_id, "worktree": worktree, "nonce": nonce,
            "session": session, "unclear": unclear, "in_terminal": bool(session) and session["session_id"] == session_id,
            "argv": ([*client, "--bg", "--name", re.sub(r"[^\w .\[\]-]", " ", title), prompt(nonce)]
                     if mode == "background" else
                     [*client, "--session-id", session_id, prompt(nonce)]),
            "start_session": {"initiation": "user_asked", "context": "fresh", "title": title[:APP_TITLE_LIMIT],
                              "prompt": prompt(nonce), "background": APP_BACKGROUND, "cwd": worktree,
                              "use_worktree": False}}


def app_link(app_session, link):
    """Check the two app values a Captain copied from the app's tools; return the link, if any."""
    if app_session is None:
        if link is not None:
            raise ShiftError("--app-link needs the matching --app-session")
        return None
    if not APP_SESSION.fullmatch(app_session):
        raise ShiftError("--app-session must be the local_<UUID> ID that start_session or list_sessions returned")
    match = APP_LINK.fullmatch(link) if link is not None else None
    if link is not None and (match is None or match.group(1) != app_session):
        raise ShiftError("--app-link must be the link list_sessions returned for that --app-session")
    return link


def kickoff_path(worktree):
    from .shift import credential_path

    return credential_path(worktree).with_name(KICKOFF_FILE)


def stage_kickoff(worktree, kickoff):
    path = kickoff_path(worktree)
    path.write_text(kickoff, encoding="utf-8")
    return path


def carries(path, nonce):
    """Whether this staged file is for this writer. A launch replay may render other kickoff text."""
    return path.exists() and nonce in path.read_text(encoding="utf-8")


def writer_environment():
    """Return this environment without Captain session markers and with the host's trusted tool lookup."""
    return {key: value for key, value in tool_environment().items() if key not in SESSION_MARKERS}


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
        found[key] = find_tool(command[0])
        if found[key] is None:
            raise ShiftError(f"Shift config {key} executable {command[0]!r} was not found on PATH; "
                             "relative and writer-writable directories are ignored; install it or correct the setting")
    try:
        # Windows looks up a bare launcher name on the Captain's PATH, not the writer's.
        subprocess.Popen([found["claude_code_terminal"], *terminal[1:], *argv], cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as error:
        raise ShiftError(f"Cannot start the Claude Code terminal launcher: {error}") from error
    return True


def start_background(argv, cwd):
    """Start one supervised background session without a window.

    Returns the short ID that `claude attach` takes, or None if the outcome is unknown. A ShiftError
    means nothing was started, such as in a folder the owner has not trusted.
    """
    client = find_tool(argv[0])
    if client is None:
        raise ShiftError(f"Shift config claude_code executable {argv[0]!r} was not found on PATH; "
                         "relative and writer-writable directories are ignored; install it or correct the setting")
    # A file, not a pipe: the background service may outlive this command and keep a pipe open.
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run([client, *argv[1:]], cwd=cwd, env=writer_environment(), stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT, timeout=BACKGROUND_TIMEOUT_SECONDS,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            return None
        except OSError as error:
            raise ShiftError(f"Cannot start a Claude Code background session: {error}") from error
        output.seek(0)
        text = output.read().decode("utf-8", errors="replace").strip()
    match = BACKGROUND_ID.search(text)
    if match:
        return match.group(1)
    # A client that was killed or crashed explains nothing and may already have handed the session over.
    if text and 0 < result.returncode < 256:
        raise ShiftError(f"Claude Code did not start a background session: {text[-500:]}")
    return None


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
            match = NONCE.search(session["first_message"])
            sessions.append({"id": session["session_id"], "cwd": str(Path(directory).resolve()),
                             "writer_nonce": match.group(1) if match else None,
                             "entrypoint": next((record["entrypoint"] for record in session["records"]
                                                 if record.get("entrypoint")), None),
                             "created_at": session["created_at"], "last_event_at": session["last_event_at"],
                             "compaction_count": session["compaction_count"]})
    return sessions
