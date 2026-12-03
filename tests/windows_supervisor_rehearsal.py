"""Disposable Windows proof. Task Scheduler operations require an isolated CI host."""

import argparse
from contextlib import ExitStack, closing, contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import traceback
import uuid
from unittest.mock import patch
from xml.sax.saxutils import escape
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phalanx import deployment
from phalanx.store import initialize, write_transaction
from phalanx import windows_supervisor as w
from phalanx.workspaces import try_file_lock

OWNER = "o" * 32
RUNNER = "r" * 32


def wire(url, method, path, headers, body):
    target = urlsplit(url)
    with closing(http.client.HTTPConnection(target.hostname, target.port, timeout=15)) as client:
        client.request(method, path, body=body.encode(), headers=dict(headers))
        response = client.getresponse()
        return {"status": response.status, "body": response.read()}


def fresh(directory):
    directory.mkdir()
    (directory / "DISPOSABLE").write_bytes(b"phalanx-windows-supervisor-v1\n")
    database = directory / "fixture.sqlite3"
    initialize(database)
    with write_transaction(database) as db:
        db.execute("INSERT INTO repositories VALUES (?, ?, ?)",
                   ("fixture", "https://github.com/example/fixture.git",
                    "2026-01-01T00:00:00.000000+00:00"))
    return database


@contextmanager
def disposable_root():
    temporary = TemporaryDirectory(prefix="phalanx-windows-supervisor-")
    try:
        yield Path(temporary.name)
    finally:
        # Task Scheduler stop can precede release of the process's working directory.
        deadline = time.monotonic() + 5
        while True:
            try:
                temporary.cleanup()
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)


def wait_for(predicate, description):
    deadline = time.monotonic() + 30
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError("Synthetic readiness gap: " + description)
        time.sleep(.05)


def fixture_supervise(args):
    config, env = deployment.configuration(args.config)
    original_launch = w.Job.launch

    def cmd_launch(job, command, environment, cwd):
        # Outside the generation directory, which admits only generation records.
        batch = args.record_dir.parent / "fixture-launch.cmd"
        # This is deliberately not the production launcher: reproduce a cmd root
        # that exits while the actual deploy/Python/Go descendants keep serving.
        batch.write_text('@echo off\nstart "" /b ' + subprocess.list2cmdline(command)
                         + '\nexit /b 0\n', encoding="utf-8")
        return original_launch(job, [os.environ["ComSpec"], "/d", "/c", str(batch)], environment, cwd)

    with patch.object(w.Job, "launch", cmd_launch):
        return w.supervise(args.config, config, env, task=args.task, record_dir=args.record_dir,
                           go_binary=args.binary)


def powershell(script, payload):
    executable = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    result = subprocess.run([str(executable), "-NoProfile", "-NonInteractive", "-Command", script],
                            input=json.dumps(payload), text=True, capture_output=True, check=False)
    if result.returncode:
        raise AssertionError("Isolated synthetic Task Scheduler operation failed: " + result.stderr)
    return result.stdout.strip()


TASK_FIXTURE = r"""
$ErrorActionPreference='Stop'
$request=[Console]::In.ReadToEnd()|ConvertFrom-Json
if (-not $request.name.StartsWith('\PhalanxSynthetic-')) { throw 'Synthetic name required' }
$service=New-Object -ComObject 'Schedule.Service'
$service.Connect()
$folder=$service.GetFolder('\')
if ($request.operation -eq 'register') {
    $null=$folder.RegisterTask($request.name,$request.xml,2,$null,$null,3,$null)
} elseif ($request.operation -eq 'run') {
    $null=$folder.GetTask($request.name).Run($null)
} elseif ($request.operation -eq 'try-run') {
    # A trigger/on-demand start attempt against a disabled task must not create an instance.
    $refused=$false
    try { $null=$folder.GetTask($request.name).Run($null) } catch { $refused=$true }
    @{refused=$refused} | ConvertTo-Json -Compress
} elseif ($request.operation -eq 'enable' -or $request.operation -eq 'disable') {
    $folder.GetTask($request.name).Enabled=($request.operation -eq 'enable')
} elseif ($request.operation -eq 'remove') {
    $task=$folder.GetTask($request.name)
    if ($task.GetInstances(0).Count -ne 0) { $task.Stop(0) }
    $folder.DeleteTask($request.name,0)
} elseif ($request.operation -eq 'status') {
    $task=$folder.GetTask($request.name)
    @{state=[int]$task.State;last_result=[long]$task.LastTaskResult;enabled=[bool]$task.Enabled;
      instances=@($task.GetInstances(0)|ForEach-Object{
          @{instance=[string]$_.InstanceGuid;engine_pid=[long]$_.EnginePID}
      })}|ConvertTo-Json -Depth 5 -Compress
} else { throw 'Unsupported fixture operation' }
"""


def xml_action(command, cwd):
    sid = powershell("[Security.Principal.WindowsIdentity]::GetCurrent().User.Value", {})
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
<RegistrationInfo><Description>Owned disposable Phalanx Windows CI fixture only</Description></RegistrationInfo>
<Principals><Principal id="Fixture"><UserId>{escape(sid)}</UserId><LogonType>InteractiveToken</LogonType>
<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
<Priority>5</Priority></Settings>
<Actions Context="Fixture"><Exec><Command>{escape(command[0])}</Command>
<Arguments>{escape(subprocess.list2cmdline(command[1:]))}</Arguments>
<WorkingDirectory>{escape(str(cwd))}</WorkingDirectory></Exec></Actions></Task>"""


def mutation(url, key, goal):
    body = json.dumps({"repository_id": "fixture", "goal": goal})
    headers = [("Authorization", "Bearer " + OWNER), ("Idempotency-Key", key),
               ("Content-Type", "application/json")]
    return wire(url, "POST", "/v1/items", headers, body), body, headers


def receipt_rows(database):
    with closing(sqlite3.connect(database)) as store:
        return store.execute("SELECT * FROM request_receipts ORDER BY scope,idempotency_key").fetchall()


def durable_identities(database):
    result = {}
    with closing(sqlite3.connect(database)) as db:
        for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            quoted = '"' + table.replace('"', '""') + '"'
            cursor = db.execute(f"SELECT * FROM {quoted}")
            columns = [entry[0] for entry in cursor.description]
            if "id" in columns:
                index = columns.index("id")
                result[table] = sorted(json.dumps(row[index], sort_keys=True) for row in cursor)
    return result


def task_rehearsal(args):
    if (os.name != "nt" or os.environ.get("PHALANX_WINDOWS_TASK_ISOLATION") != "1"
            or os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_OS") != "Windows"):
        raise SystemExit("REQUIRED ENVIRONMENT GAP: use the existing isolated Windows CI host; "
                         "Task Scheduler proof must not run or be counted as skipped on a shared host")
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "attempt.json").write_text(json.dumps({
        "status": "in_progress", "scope": "owned disposable isolated Windows TaskScheduler proof",
        "source": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "binary_sha256": hashlib.sha256(args.binary.read_bytes()).hexdigest(), "passed": False,
    }, indent=2), encoding="utf-8")
    with disposable_root() as root, ExitStack() as stack:
        database = fresh(root / "owned")
        lock_path = database.with_name(database.name + ".service.lock")
        lock_path.touch()
        home = deployment.initialize(root / "supervised")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        config_path = home / "deployment.json"
        config = json.loads(config_path.read_text())
        config["server"]["port"] = port
        config_path.write_text(json.dumps(config), encoding="utf-8")
        (home / "private.env").write_text(
            f"PHALANX_DB={database}\nPHALANX_OWNER_TOKEN={OWNER}\nPHALANX_RUNNER_TOKEN={RUNNER}\n",
            encoding="utf-8")
        # The task receives only synthetic settings; inherited PHALANX_* settings
        # cannot replace the fixture's database or credentials.
        fixture_env = {key: value for key, value in os.environ.items() if not key.startswith("PHALANX_")}
        fixture_env["PYTHONPATH"] = str(ROOT)
        name = "\\PhalanxSynthetic-" + uuid.uuid4().hex
        records = home / "generations"
        records.mkdir()
        failure = home / "fixture-failure.json"
        command = [sys.executable, "-P", str(Path(__file__).resolve()), "--fixture-supervise",
                   "--config", str(config_path), "--record-dir", str(records),
                   "--task", name, "--binary", str(args.binary)]
        task_xml = xml_action(command, ROOT)
        powershell(TASK_FIXTURE, {"operation": "register", "name": name, "xml": task_xml})
        stack.callback(powershell, TASK_FIXTURE, {"operation": "remove", "name": name})
        # A separate unrelated task must remain running throughout both stops.
        unrelated_name = "\\PhalanxSynthetic-" + uuid.uuid4().hex
        unrelated_xml = xml_action(
            [sys.executable, "-I", "-c", "import threading; threading.Event().wait()"], root)
        powershell(TASK_FIXTURE, {"operation": "register", "name": unrelated_name, "xml": unrelated_xml})
        stack.callback(powershell, TASK_FIXTURE, {"operation": "remove", "name": unrelated_name})
        powershell(TASK_FIXTURE, {"operation": "run", "name": unrelated_name})
        unrelated = w.task_control("inspect", task=unrelated_name)["task"]

        # Task Scheduler doesn't inherit the launching process environment. The
        # fixture worker explicitly sets only its source location below.
        url = f"http://127.0.0.1:{port}"

        def healthy():
            try:
                return wire(url, "GET", "/v1/owner/status",
                            [("Authorization", "Bearer " + OWNER)], "")["status"] == 200
            except OSError:
                return False

        def start(generation):
            record = records / f"generation-{generation:08d}.json"
            powershell(TASK_FIXTURE, {"operation": "run", "name": name})

            def recorded():
                if failure.is_file():
                    details = json.loads(failure.read_text())
                    (args.output / "worker-failure.json").write_text(json.dumps(details, indent=2))
                    raise AssertionError("Owned fixture supervisor failed: " + details["error"])
                if record.is_file():
                    try:
                        return json.loads(record.read_text())
                    except json.JSONDecodeError:
                        return False
                return False

            try:
                wait_for(recorded, "ownership record")
            except BaseException:
                status = powershell(TASK_FIXTURE, {"operation": "status", "name": name})
                (args.output / "task-status-at-failure.json").write_text(status, encoding="utf-8")
                raise
            wait_for(healthy, "owned Go readiness")
            owned = json.loads(record.read_text())
            native = w._native()
            supervisor = w.Original.capture(native, owned["supervisor"]["pid"], w._query,
                                            expected=owned["supervisor"], duplicate=True)
            try:
                root_handle = native.duplicate(supervisor.handle, owned["root_handle"])
                try:
                    native.wait(root_handle)
                    assert native.exited(root_handle), "cmd root did not exit"
                finally:
                    native.close(root_handle)
            finally:
                supervisor.close()
            with try_file_lock(lock_path) as acquired:
                assert not acquired, "API did not retain the shared lock"
            return owned

        with patch.dict(os.environ, fixture_env, clear=True):
            config, env = deployment.configuration(config_path)
        first = start(1)
        accepted, accepted_body, accepted_headers = mutation(url, "accepted-before-stop", "Accepted synthetic work")
        assert accepted["status"] == 201, accepted
        unknown_body = json.dumps({"repository_id": "fixture", "goal": "Unknown caller outcome"})
        unknown_headers = [("Authorization", "Bearer " + OWNER), ("Idempotency-Key", "unknown-before-stop"),
                           ("Content-Type", "application/json")]
        before_unknown = receipt_rows(database)
        with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
            raw_request = (f"POST /v1/items HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                    + "".join(f"{key}: {value}\r\n" for key, value in unknown_headers)
                    + f"Content-Length: {len(unknown_body.encode())}\r\nConnection: close\r\n\r\n"
                    + unknown_body)
            client.sendall(raw_request.encode())
            # Intentionally receive no HTTP response: caller outcome remains unknown.
            wait_for(lambda: len(receipt_rows(database)) > len(before_unknown), "unknown request durability witness")
        identities = durable_identities(database)
        receipts = receipt_rows(database)
        first_receipt = w.stop(config_path, config, env, task=name, record_dir=records,
                               receipt=args.output / "first-stop.json")
        assert first_receipt["stopped"] and first_receipt["root_exit_before_child"], first_receipt
        assert first_receipt["generation"] == 1, first_receipt
        assert first_receipt["task_match"] == "original" and first_receipt["task_disabled"], first_receipt
        assert (first_receipt["disabled_task"]["definition_hash"]
                != first_receipt["task"]["definition_hash"]), first_receipt
        json.loads(powershell(TASK_FIXTURE, {"operation": "try-run", "name": name}))
        time.sleep(2)  # Give a wrongly accepted start time to appear; the proof is its absence.
        status = json.loads(powershell(TASK_FIXTURE, {"operation": "status", "name": name}))
        assert not status["enabled"] and not status["instances"], status
        assert not failure.exists(), "Disabled task started a worker"
        assert w.task_control("inspect", task=unrelated_name)["task"] == unrelated
        assert not healthy(), "Original API still serving"
        assert receipt_rows(database) == receipts, "Stopping changed durable receipts"
        # Restart is only the operator's re-enable: the unchanged action allocates generation 2.
        powershell(TASK_FIXTURE, {"operation": "enable", "name": name})
        second = start(2)
        assert first["containment_id"] != second["containment_id"], "Restart reused containment"
        assert second["predecessor"]["generation"] == 1, second
        replay = wire(url, "POST", "/v1/items", accepted_headers, accepted_body)
        assert replay == accepted, "Accepted original-key replay changed"
        reconciled = wire(url, "POST", "/v1/items", unknown_headers, unknown_body)
        assert reconciled["status"] == 201, reconciled
        assert receipt_rows(database) == receipts, "Original-key reconciliation duplicated a write"
        assert durable_identities(database) == identities, "Restart/replay changed durable identities"
        # A crashed supervisor's Job closes; the next trigger proves it retired and restarts.
        os.kill(second["supervisor"]["pid"], signal.SIGTERM)
        wait_for(lambda: not healthy(), "crashed supervisor containment exit")
        wait_for(lambda: not json.loads(powershell(TASK_FIXTURE, {"operation": "status", "name": name}))[
            "instances"], "crashed task instance exit")
        third = start(3)
        assert third["predecessor"]["generation"] == 2, third
        assert third["containment_id"] != second["containment_id"], "Crash restart reused containment"
        assert receipt_rows(database) == receipts
        # The operator may disable the exact original first; stop accepts only that change.
        powershell(TASK_FIXTURE, {"operation": "disable", "name": name})
        second_receipt = w.stop(config_path, config, env, task=name, record_dir=records,
                                receipt=args.output / "second-stop.json")
        assert second_receipt["stopped"] and second_receipt["generation"] == 3, second_receipt
        assert second_receipt["task_match"] == "disabled-original", second_receipt
        assert second_receipt["disabled_task"] == second_receipt["task"], second_receipt
        assert w.task_control("inspect", task=unrelated_name)["task"] == unrelated
        assert receipt_rows(database) == receipts
        with try_file_lock(lock_path) as acquired:
            assert acquired, "Shared lock was not released"
        for record in sorted(records.glob("generation-*.json")):
            shutil.copy(record, args.output / record.name)
        with closing(sqlite3.connect(database)) as store:
            assert store.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        (args.output / "proof.json").write_text(json.dumps({
            "passed": True, "scope": "owned disposable cmd/deploy/Go task; no production adoption",
            "source": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
            "binary_sha256": hashlib.sha256(args.binary.read_bytes()).hexdigest(),
            "accepted_original_key_replay": True, "transport_unknown_original_key_reconciliation": True,
            "durable_identities_unchanged": True, "receipt_count": len(receipts),
            "unrelated_task_preserved": True, "database_rollback": False,
            "disabled_before_instance_stop": True, "disabled_task_not_restartable": True,
            "operator_predisabled_original_accepted": True,
            "reenable_restart_without_new_record_path": True, "crash_restart_generation": 3,
            "historical_mismatch_cause": "UNKNOWN",
        }, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--fixture-supervise", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--record-dir", type=Path)
    parser.add_argument("--task")
    args = parser.parse_args()
    if args.fixture_supervise:
        # Scheduler actions do not inherit their caller's process environment.
        # Only the already-gated parent registers this disposable worker action.
        marker = args.config.parent.parent / "owned" / "DISPOSABLE"
        if (os.name != "nt" or not args.task.startswith("\\PhalanxSynthetic-")
                or not marker.is_file() or marker.read_bytes() != b"phalanx-windows-supervisor-v1\n"):
            raise SystemExit("Owned disposable task fixture required")
        os.environ["PYTHONPATH"] = str(ROOT)
        for key in list(os.environ):
            if key.startswith("PHALANX_") and key != "PHALANX_WINDOWS_TASK_ISOLATION":
                del os.environ[key]
        try:
            return fixture_supervise(args)
        except BaseException as error:
            details = {"error": str(error), "type": type(error).__name__,
                       "diagnostic": getattr(error, "diagnostic", None),
                       "traceback": traceback.format_exc(), "historical_cause": "UNKNOWN"}
            (args.record_dir.parent / "fixture-failure.json").write_text(
                json.dumps(details, indent=2), encoding="utf-8")
            raise
    task_rehearsal(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
