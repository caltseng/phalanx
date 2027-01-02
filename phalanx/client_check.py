"""Check that writers' `work_command` runs the same Phalanx client as this Captain command.

A client adoption switches the Captain's `phx` wrapper to a new snapshot. Writer kickoffs embed
the shift config's `work_command` instead, so a partial adoption launches writers on the old
client, whose CLI may lack commands the current kickoff names.
"""

from functools import cache
from importlib import resources
import json
import os
from pathlib import Path
import re
import subprocess

from .tool_path import require_tool, tool_environment

DEFAULT_WORK_COMMAND = "python -m phalanx work"
PROBE_TIMEOUT_SECONDS = 120
# Writer sessions start from the kickoff text, not the Captain wrapper's interpreter environment.
_WRAPPER_ENVIRONMENT = ("PYTHONPATH", "PYTHONHOME")
_KICKOFF_WORK = re.compile(r"`\$work ([a-z][a-z-]*)")
_SHIFT_PROMPT = re.compile(r"(?:shift prompt|\$shift_prompt) ([a-z][a-z-]*)")
_PROGRAM = re.compile(r'\s*(?:"([^"]+)"|(\S+))')
_PHX_WORK = re.compile(r"`phx work ([a-z][a-z-]*)")


def active_client():
    return str(Path(__file__).resolve().parent)


def _same_path(left, right):
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def _prompt_text(name):
    path = resources.files("phalanx").joinpath("prompts", f"{name}.md")
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def kickoff_references():
    """Work subcommands and shift prompts the writer kickoff names, including in the prompts it names."""
    worker = _prompt_text("worker")
    commands = set(_KICKOFF_WORK.findall(worker))
    prompts = set(_SHIFT_PROMPT.findall(worker))
    for name in prompts:
        commands.update(_PHX_WORK.findall(_prompt_text(name)))
    return {"work_commands": sorted(commands), "prompts": sorted(prompts)}


@cache
def _probe(work_command, cwd):
    environment = {key: value for key, value in tool_environment().items()
                   if key.upper() not in _WRAPPER_ENVIRONMENT}
    completed = subprocess.run(f"{work_command} client", shell=True, cwd=cwd, env=environment,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=PROBE_TIMEOUT_SECONDS)
    if completed.returncode:
        # The shell looked the program up on the trusted PATH; cmd reports a missing one only as exit 1.
        if completed.returncode == (1 if os.name == "nt" else 127) and (match := _PROGRAM.match(work_command)):
            program = match[1] or match[2]
            if os.path.isabs(program) or not os.path.dirname(program):
                require_tool(program)
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        raise ValueError(f"exit {completed.returncode}: {detail[-1] if detail else 'no output'}")
    try:
        reported = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("its output is not the client report JSON") from error
    if not isinstance(reported, dict) or not isinstance(reported.get("phalanx"), str):
        raise ValueError("its output is not the client report JSON")
    return reported


def client_check(config):
    """Compare the client `work_command` runs with this one. Returns the result; `ok` is false on mismatch."""
    command = config.get("work_command", DEFAULT_WORK_COMMAND)
    worktrees = config.get("worktrees")
    cwd = worktrees if worktrees and Path(worktrees).is_dir() else None
    active = active_client()
    expected = kickoff_references()
    result = {"ok": True, "work_command": command, "active_client": active, "kickoff_references": expected}
    try:
        reported = _probe(command, cwd)
    except FileNotFoundError as error:
        reason = f"`{command} client` cannot start: {error}"
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        reason = f"`{command} client` failed ({error}); it likely runs a client older than the active one"
    else:
        result["work_client"] = reported["phalanx"]
        missing = [f"work {name}" for name in expected["work_commands"]
                   if name not in reported.get("work_commands", ())]
        missing += [f"shift prompt {name}" for name in expected["prompts"] if name not in reported.get("prompts", ())]
        if not _same_path(reported["phalanx"], active):
            reason = f"work_command runs the Phalanx client at {reported['phalanx']}, not the active client at {active}"
        elif missing:
            reason = f"work_command's client lacks commands the writer kickoff names: {', '.join(missing)}"
        else:
            return result
    return {**result, "ok": False, "kind": "client_snapshot_mismatch", "reason": reason,
            "recovery": "Finish the client adoption (docs/deployment.md#client-adoption): point work_command and every "
                        "other snapshot-bound launcher at the active client, then run `phx shift client-check`. "
                        "Don't create writer sessions from kickoffs embedding this work_command; rerunning the "
                        "launch replays the same reservation with a corrected kickoff."}


def client_mismatch(config):
    """The mismatch to flag on launch and status output, or None when work_command runs this client."""
    result = client_check(config)
    return None if result["ok"] else {key: result[key] for key in
                                      ("kind", "reason", "recovery", "work_command", "active_client")}
