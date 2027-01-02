"""Coalesce direct maintenance across local Captain wakes and handoffs."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
from time import monotonic, sleep

from .api_client import APIError
from .file_lock import try_file_lock
from .json_utils import write_json
from .preview_budget import PreviewBudgetExceeded, remaining, time_slice
from . import reclaim_fence as fence
from .tool_path import require_tool
from .worktree_inventory import ScopeRejected, exact_targets
from .workspaces import WorkspaceError


INTERVAL = timedelta(days=1)
DAILY_LIMIT = 5
PREVIEW_TIMEOUT = 90
PREVIEW_ONLY = ("Scheduled maintenance only previews; a preview or its receipt never authorizes removal. "
                "Remove operator-selected checkouts with "
                "`phx shift worktree-reclaim --apply --target PATH HEAD --authorization TEXT`")
UNCERTAIN_HOLD = "An uncertain removal awaits maintenance-reconcile"


def _receipt_path(config):
    root = Path(config["worktrees"]).resolve()
    return root.with_name(f".{root.name}.phalanx-maintenance.json")


def _apply_receipt_path(config):
    root = Path(config["worktrees"]).resolve()
    return root.with_name(f".{root.name}.phalanx-reclaim.json")


def _receipt(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if datetime.fromisoformat(data["started_at"]).utcoffset() is None:
        raise ValueError("Maintenance receipt has no time zone")
    if data["state"] not in {"running", "finished", "failed", "rejected"}:
        raise ValueError("Unrecognized maintenance receipt state")
    cursor = data.get("preview_cursor")
    if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 2
                               or not all(isinstance(part, str) for part in cursor)):
        raise ValueError("Invalid maintenance preview cursor")
    return data


def _due(receipt, now):
    return not receipt or now >= datetime.fromisoformat(receipt["started_at"]) + INTERVAL


def _uncertain(last):
    if not last or last.get("reconciled"):
        return None
    if last.get("uncertain"):
        return last["uncertain"]
    if last["state"] in {"running", "failed"} and last.get("exclusive"):
        return {"started_at": last["started_at"], "targets": last["exclusive"]}
    return None


def maintenance_status(config):
    try:
        path = _receipt_path(config)
        receipt = _receipt(path)
        return {"due": _due(receipt, datetime.now(UTC)), "receipt": str(path),
                "last_batch": receipt and {key: receipt[key] for key in ("started_at", "state")}}
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"due": False, "reason": f"Maintenance state unavailable: {error}"}


def _command(argv):
    return subprocess.run([require_tool(argv[0]), *argv[1:]], capture_output=True, check=True, text=True,
                          timeout=remaining(10)).stdout


def _posix_processes():
    rows = {}
    for line in _command(["ps", "-ax", "-o", "pid=", "-o", "lstart=", "-o", "time=", "-o", "rss="]).splitlines():
        pid, *start, elapsed, rss = line.split()
        days, _, clock = elapsed.rpartition("-")
        seconds = float(days or 0) * 86400
        seconds += sum(float(value) * 60**unit for unit, value in enumerate(reversed(clock.split(":"))))
        rows[(int(pid), tuple(start))] = seconds, int(rss) * 1024
    return rows


def resource_sample():
    """PID and counter observations are diagnostics, not resource identities or permissions."""
    host_available = None
    try:
        if os.name == "nt":
            raw = _command(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
$ErrorActionPreference = 'Stop'
function Read-Processes {
    Get-Process | ForEach-Object {
        if ($null -ne $_.CPU -and $null -ne $_.StartTime) {
            @{pid=$_.Id; start=$_.StartTime.Ticks; cpu=$_.CPU; rss=$_.WorkingSet64}
        }
    }
}
$before = @{}
$timer = [Diagnostics.Stopwatch]::StartNew()
Read-Processes | ForEach-Object { $before[$_.pid] = $_ }
Start-Sleep -Seconds 1
$after = @(Read-Processes)
$elapsed = $timer.Elapsed.TotalSeconds
$processes = @(foreach ($p in $after) {
    $previous = $before[$p.pid]
    if ($previous -and $previous.start -eq $p.start -and $p.cpu -ge $previous.cpu) {
        @{pid=$p.pid; cpu_percent=[Math]::Round(100 * ($p.cpu - $previous.cpu) / $elapsed, 1); rss_bytes=$p.rss}
    }
})
$available = $null
try {
    Add-Type -AssemblyName Microsoft.VisualBasic
    $available = (New-Object Microsoft.VisualBasic.Devices.ComputerInfo).AvailablePhysicalMemory
} catch [System.Management.Automation.RuntimeException] {
    # The optional memory counter is reported as unknown.
}
@{processes=$processes; available_bytes=$available} | ConvertTo-Json -Compress
"""])
            data = json.loads(raw)
            host_available = data["available_bytes"]
            rows = data["processes"]
        else:
            first = _posix_processes()
            started = monotonic()
            sleep(remaining(1))
            second = _posix_processes()
            elapsed = monotonic() - started
            rows = [{"pid": key[0], "cpu_percent": round(100 * (cpu - first[key][0]) / elapsed, 1),
                     "rss_bytes": rss} for key, (cpu, rss) in second.items()
                    if key in first and cpu >= first[key][0]]
            if "SC_AVPHYS_PAGES" in os.sysconf_names:
                available = os.sysconf("SC_AVPHYS_PAGES")
                if available >= 0:
                    host_available = available * os.sysconf("SC_PAGE_SIZE")
        if not rows:
            raise ValueError("No current process counters")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, PreviewBudgetExceeded) as error:
        return {"state": "unavailable", "reason": type(error).__name__, "action": "skip resource cleanup"}
    return {"state": "observed", "available_memory_bytes": host_available,
            "memory_reason": "Available-memory counter unknown" if host_available is None else None,
            "top_cpu": sorted(rows, key=lambda row: -row["cpu_percent"])[:5],
            "top_memory": sorted(rows, key=lambda row: -row["rss_bytes"])[:5],
            "action": "no process action; native exact-target ownership and no live consumer are not verified"}


def _lock_path(config):
    return _receipt_path(config).with_suffix(".lock")


def maintenance(config, preview):
    """Run one due preview-only batch."""
    path = _receipt_path(config)
    with try_file_lock(_lock_path(config)) as acquired:
        if not acquired:
            return {"state": "skipped", "reason": "Another local maintenance batch owns the lock"}
        last = _receipt(path)
        started = datetime.now(UTC)
        if not _due(last, started):
            return {"state": "skipped", "reason": "Already claimed within the daily cadence",
                    "last_batch": last}
        cursor = last.get("preview_cursor") if last else None
        batch = {"state": "running", "started_at": started.isoformat(), "uncertain": _uncertain(last),
                 "exact_apply_uncertain": _uncertain(_receipt(_apply_receipt_path(config))),
                 "apply_blocker": PREVIEW_ONLY, "preview_cursor": cursor}
        write_json(path, batch)

        def checkpoint(repository, after):
            batch["preview_cursor"] = [repository, after]
            write_json(path, batch)

        try:
            with time_slice(PREVIEW_TIMEOUT):
                with time_slice(10):
                    batch["resources"] = resource_sample()
                batch["resources"]["sampled_at"] = datetime.now(UTC).isoformat()
                write_json(path, batch)
                batch["worktrees"] = preview(cursor, checkpoint)
                remaining(0)
            batch["state"] = "finished"
        except (APIError, OSError, PreviewBudgetExceeded, WorkspaceError) as error:
            batch.update(state="failed", reason=str(error))
        batch["finished_at"] = datetime.now(UTC).isoformat()
        write_json(path, batch)
        return batch


def exact_reclaim(config, pairs, authorization, apply):
    """Remove only operator-selected exact ``(path, HEAD)`` targets under the maintenance lock.

    Targets come solely from this invocation; previews and receipts are never consulted as
    authority. Scope is validated before the receipt claims the targets, and the claim is written
    before any removal so an interruption holds later removals until reconciled.
    """
    if not isinstance(authorization, str) or not authorization.strip():
        raise WorkspaceError("Exact reclamation requires an operator authorization note for this operation")
    if not fence.SUPPORTED:
        raise WorkspaceError(fence.MISSING_CAPABILITY)
    path = _apply_receipt_path(config)
    with try_file_lock(_lock_path(config)) as acquired:
        if not acquired:
            raise WorkspaceError("Maintenance or another removal owns the lock; nothing was removed")
        last = _receipt(path)
        if _uncertain(_receipt(_receipt_path(config))) or _uncertain(last):
            raise WorkspaceError(f"{UNCERTAIN_HOLD}; nothing was removed")
        targets = exact_targets(config, pairs)
        record = {"state": "running", "started_at": datetime.now(UTC).isoformat(),
                  "authorization": authorization.strip(),
                  "exclusive": {str(target): head for target, head in targets.items()}}
        write_json(path, record)
        try:
            record["applied"] = apply(targets)
            if record["applied"]["uncertain_removals"]:
                record["uncertain"] = {"started_at": record["started_at"], "targets": record["exclusive"]}
            record["state"] = "finished"
        except ScopeRejected as error:
            # Refused while matching scope, before any target was inspected for removal.
            record.update(state="rejected", reason=str(error))
        except (APIError, OSError, WorkspaceError) as error:
            record.update(state="failed", reason=str(error))
        record["finished_at"] = datetime.now(UTC).isoformat()
        write_json(path, record)
        return record


def reconcile_maintenance(config, started_at, evidence):
    """Clear an interrupted-removal hold after the operator inspects every exact target."""
    with try_file_lock(_lock_path(config)) as acquired:
        if not acquired:
            raise WorkspaceError("Maintenance is active; reconcile only after the lock is free")
        for path in (_receipt_path(config), _apply_receipt_path(config)):
            last = _receipt(path)
            if last and last.get("reconciled", {}).get("started_at") == started_at:
                return last
            uncertain = _uncertain(last)
            if evidence.strip() and uncertain and uncertain["started_at"] == started_at:
                last["reconciled"] = {**uncertain, "evidence": evidence}
                write_json(path, last)
                return last
        raise WorkspaceError("Reconciliation requires the exact interrupted batch timestamp and inspection evidence")