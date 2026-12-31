"""Local proof of which reconciler owns the state and has completed a clean pass."""

from datetime import UTC, datetime, timedelta
from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from time import sleep

from .file_lock import try_file_lock
from .json_utils import write_json

RECEIPT = "reconciler-status.json"
LIVE_LOCK = "reconciler-live.lock"
STATE_LOCK = "reconciler.lock"
MAX_HEARTBEAT_AGE = timedelta(minutes=5)


@cache
def client_identity():
    package = Path(__file__).resolve().parent
    digest = sha256()
    for path in sorted((*package.rglob("*.py"), *package.glob("prompts/*.md"))):
        digest.update(path.relative_to(package).as_posix().encode())
        digest.update(b"\0")
        digest.update(sha256(path.read_bytes()).digest())
    return {"package": str(package), "fingerprint": digest.hexdigest()}


class PassReceipt:
    def __init__(self, state):
        self.path = state / RECEIPT
        self.data = {
            "client": client_identity(), "pid": os.getpid(), "started_at": datetime.now(UTC).isoformat(),
            "heartbeat_at": None, "last_pass_at": None, "last_success_at": None, "consecutive_failures": 0,
        }
        self.save()

    def save(self):
        for attempt in range(4):
            try:
                write_json(self.path, self.data, newline=True)
                return
            except PermissionError:
                # Windows can refuse replacement while a status reader has the file open.
                if os.name != "nt" or attempt == 3:
                    raise
                sleep(0.05)

    def heartbeat(self):
        self.data["heartbeat_at"] = datetime.now(UTC).isoformat()
        self.save()

    def completed(self, *, success):
        self.data["last_pass_at"] = datetime.now(UTC).isoformat()
        if success:
            self.data["last_success_at"] = self.data["last_pass_at"]
            self.data["consecutive_failures"] = 0
        else:
            self.data["consecutive_failures"] += 1
        self.save()


def timestamp(value):
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(UTC)
    raise ValueError("Expected an ISO 8601 timestamp with a timezone")


def windows_task_result(name):
    if os.name != "nt":
        raise ValueError("--windows-task is only supported on Windows")
    command = (
        "$ErrorActionPreference='Stop'; "
        "$task = @(Get-ScheduledTaskInfo -TaskName $env:PHX_STATUS_TASK); "
        "if ($task.Count -ne 1) { throw 'Expected exactly one scheduled task' }; "
        "[Console]::WriteLine($task[0].LastTaskResult)"
    )
    # The scheduler query does not need access to Phalanx credentials.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PHALANX_")}
    env["PHX_STATUS_TASK"] = name
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, env=env,
                            check=True)
    return int(result.stdout.strip()) & 0xFFFFFFFF


def reconcile_status(state, *, since=None, windows_task=None):
    expected = client_identity()
    result = {"ok": False, "expected_client": expected, "reconciler": None, "errors": []}
    errors = result["errors"]
    path = state / RECEIPT
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
        result["reconciler"] = receipt
        if not (state / LIVE_LOCK).is_file():
            errors.append("No live reconciler has published a receipt for this state directory")
        else:
            with try_file_lock(state / LIVE_LOCK) as unlocked:
                if unlocked:
                    errors.append("The reconciler that published the receipt is no longer running")
            # A replacement can take over between reading the receipt and probing the lock.
            if json.loads(path.read_text(encoding="utf-8"))["started_at"] != receipt["started_at"]:
                errors.append("The reconciler restarted during the status check; retry")
        if receipt["client"] != expected:
            errors.append("The running reconciler does not match this client snapshot")
        now = datetime.now(UTC)
        heartbeat = receipt["heartbeat_at"]
        if heartbeat is None or not now - MAX_HEARTBEAT_AGE <= timestamp(heartbeat) <= now:
            errors.append("The reconciler has no fresh heartbeat")
        started = timestamp(receipt["started_at"])
        success = receipt["last_success_at"]
        if (since is not None and started < since) or success is None or not started <= timestamp(success) <= now:
            errors.append("No clean reconciler pass from a process started after the requested cutoff"
                          if since is not None else "No clean pass from this reconciler process")
        failures = receipt["consecutive_failures"]
        if failures:
            errors.append(f"Reconciler failed {failures} consecutive passes; see the pass log")
    except FileNotFoundError:
        try:
            held = False
            if (state / STATE_LOCK).is_file():
                with try_file_lock(state / STATE_LOCK) as unlocked:
                    held = not unlocked
            errors.append("The state lock is held without a live receipt; check for an old or starting reconciler"
                          if held else "No reconciler receipt; the configured client has not reported a pass")
        except OSError as error:
            errors.append(f"Cannot inspect the reconciler state lock: {error}")
    except (OSError, ValueError, TypeError, KeyError) as error:
        errors.append(f"Cannot read reconciler status {path}: {error}")
    if windows_task is not None:
        try:
            code = windows_task_result(windows_task)
            result["last_task_result"] = code
            # Running and an ignored overlapping trigger are not failed passes.
            if code not in (0, 0x41301, 0x800710E0):
                errors.append(f"Scheduled task {windows_task!r} reported failure (0x{code:08X})")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append(f"Cannot query scheduled task {windows_task!r}: {error}")
    result["ok"] = not errors
    return result
