"""Bounded, non-mutating check of the local prerequisites for Claude Code Captains and writers.

Each check reports a fixed state and never relays tool output, which can name accounts. Anything
it cannot establish is `unknown`. Sign-in and folder trust are only observed, never changed.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess

from . import claude_code

PROBE_TIMEOUT_SECONDS = 10
BLOCKER_LIMIT = 512
TRUSTED = "trusted"
BLOCKING = {"missing", "signed_out"}
INSTALL_CLAUDE = ("install Claude Code (https://code.claude.com/docs/en/setup) or set claude_code in the shift "
                  "config to its path; restart the Captain if it stays missing")
INSTALL_GH = "install GitHub CLI (https://cli.github.com); restart the Captain if it stays missing"


def _run(argv, environment, timeout):
    """Return (exit code, stdout, stderr), or None when the tool cannot run or answer in time."""
    try:
        process = subprocess.Popen(argv, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Don't drain the pipe again: a surviving grandchild of a .cmd shim could hold it open.
        process.kill()
        try:
            process.wait(1)
        except subprocess.TimeoutExpired:
            pass
        return None
    return process.returncode, stdout, stderr


def _state_file():
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(configured) if configured else Path.home()) / ".claude.json"


def _claude_login(executable, environment, timeout):
    # `claude auth status` creates a missing state file, so it only runs once one exists.
    # A configured wrapper may not accept the subcommand at all.
    if Path(executable).stem.lower() != "claude" or not _state_file().is_file():
        return "unknown"
    result = _run([executable, "auth", "status"], environment, timeout)
    try:
        logged_in = json.loads(result[1]).get("loggedIn") if result else None
    except (ValueError, AttributeError):
        return "unknown"
    return "signed_in" if logged_in is True else "signed_out" if logged_in is False else "unknown"


def _gh_login(executable, environment, timeout):
    result = _run([executable, "auth", "status", "--hostname", "github.com"], environment, timeout)
    if result is None:
        return "unknown"
    if result[0] == 0:
        return "signed_in"
    # gh also exits nonzero when it cannot reach GitHub to verify a stored login.
    return "signed_out" if "not logged into any" in "".join(result[1:]).lower() else "unknown"


def _trust(config):
    """Report each mapped checkout's recorded folder-trust answer.

    Claude Code keys trust on the main checkout's root, for its Git worktrees too. A trusted parent
    folder doesn't cover a repository inside it
    (https://code.claude.com/docs/en/permissions#project-allow-rules-and-workspace-trust).
    """
    try:
        projects = json.loads(_state_file().read_text(encoding="utf-8-sig"))["projects"]
        trusted = {os.path.normcase(os.path.normpath(path)) for path, entry in projects.items()
                   if entry.get("hasTrustDialogAccepted") is True}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        trusted = None
    # The desktop app asks separately, and a wrapper may select another configuration directory.
    terminal = config.get("claude_code_launch") != "app"
    direct = Path((config.get("claude_code") or ["claude"])[0]).stem.lower() == "claude"
    states = {}
    for repository, mapping in config["repositories"].items():
        if not mapping or not mapping.get("checkout"):
            continue
        checkout = Path(mapping["checkout"])
        spellings = {os.path.normcase(path) for path in (os.path.abspath(checkout), checkout.resolve())}
        # Only a main checkout has a .git directory; trust for a home directory is never recorded.
        known = (trusted is not None and terminal and direct and (checkout / ".git").is_dir()
                 and checkout.resolve() != Path.home().resolve())
        states[repository] = (TRUSTED if trusted and spellings & trusted else "untrusted" if known else "unknown")
    return states


def readiness(config, *, timeout=PROBE_TIMEOUT_SECONDS):
    # Writers start with this environment, so a tool installed after the Captain started counts as found.
    environment = claude_code.writer_environment()
    path = environment.get("PATH")
    app = config.get("claude_code_launch") == "app"
    claude = shutil.which((config.get("claude_code") or ["claude"])[0], path=path)
    gh = shutil.which("gh", path=path)
    checks = {
        "claude_cli": "found" if claude else "missing",
        "claude_login": _claude_login(claude, environment, timeout) if claude and not app else "unknown",
        "gh_cli": "found" if gh else "missing",
        "gh_login": _gh_login(gh, environment, timeout) if gh else "unknown",
        "claude_code_terminal": "configured" if config.get("claude_code_terminal") else "not_configured",
    }
    if app:
        # The desktop app runs its own client and sign-in, and no terminal is opened.
        for name in ("claude_cli", "claude_login", "claude_code_terminal"):
            del checks[name]
    remedies = {
        "claude_cli": ("agent", INSTALL_CLAUDE),
        "claude_login": ("owner", "run `claude auth login`"),
        "gh_cli": ("agent", INSTALL_GH),
        "gh_login": ("owner", "run `gh auth login`"),
        "claude_code_terminal": ("agent", "set claude_code_terminal in the shift config "
                                          "(docs/claude-code.md#configuration)"),
    }
    ready = {"found", "signed_in", "configured"}
    actions = [{"check": name, "state": state, "blocking": state in BLOCKING,
                "actor": remedies[name][0], "fix": remedies[name][1]}
               for name, state in checks.items() if state not in ready]
    blockers = [f"{action['check']} {action['state']} ({action['actor']}: {action['fix']})"
                for action in actions if action["blocking"]]
    blocker = "Claude Code launch blocked: " + "; ".join(blockers) if blockers else None
    if blocker and len(blocker) > BLOCKER_LIMIT:
        blocker = blocker[:BLOCKER_LIMIT - 3] + "..."
    # Missing trust holds back only its own repository, so the Captain keeps launching the others.
    trust, blocks = _trust(config), {}
    for repository, state in trust.items():
        if state == TRUSTED:
            continue
        fix = f"run `claude` in {config['repositories'][repository]['checkout']} and answer its folder trust prompt"
        actions.append({"check": "repository_trust", "repository": repository, "state": state,
                        "blocking": state == "untrusted", "actor": "owner", "fix": fix})
        if state == "untrusted":
            blocks[repository] = f"Folder trust needed: owner: {fix}, then run `phx shift heartbeat`"
    return {"runtime": claude_code.RUNTIME, "checks": checks, "repository_trust": trust, "actions": actions,
            "blocker": blocker, "repository_blocks": blocks}
