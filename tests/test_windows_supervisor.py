from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from phalanx import windows_supervisor as w
from test_bootstrap import ServerFixture
from timing import WAIT_SECONDS
import windows_supervisor_rehearsal as rehearsal


class RehearsalCleanupTest(unittest.TestCase):
    def test_temporary_sharing_violation_retries_until_owned_root_is_removed(self):
        temporary = Mock(name="temporary")
        temporary.name = "disposable-fixture"
        temporary.cleanup.side_effect = [PermissionError("directory still held"), None]
        with patch.object(rehearsal, "TemporaryDirectory", return_value=temporary), \
                patch.object(rehearsal.time, "sleep"):
            with rehearsal.disposable_root() as root:
                self.assertEqual(root, Path(temporary.name))
        self.assertEqual(temporary.cleanup.call_count, 2)

    def test_persistent_sharing_violation_remains_a_visible_failure(self):
        temporary = Mock(name="temporary")
        temporary.name = "disposable-fixture"
        temporary.cleanup.side_effect = PermissionError("directory still held")
        with patch.object(rehearsal, "TemporaryDirectory", return_value=temporary), \
                patch.object(rehearsal.time, "monotonic", side_effect=[0, 6]):
            with self.assertRaisesRegex(PermissionError, "directory still held"):
                with rehearsal.disposable_root():
                    pass


class RehearsalFixtureTest(ServerFixture, unittest.TestCase):
    def test_native_seed_and_original_key_replay_need_no_historical_source(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        database = rehearsal.fresh(root / "owned")
        server = self.start_server(database)
        accepted, body, headers = rehearsal.mutation(self.url, "native-rehearsal", "Synthetic work")
        self.assertEqual(accepted["status"], 201, accepted)
        identities = rehearsal.durable_identities(database)
        receipts = rehearsal.receipt_rows(database)
        self.stop_server(server)
        self.start_server(database)
        self.assertEqual(rehearsal.wire(self.url, "POST", "/v1/items", headers, body), accepted)
        self.assertEqual(rehearsal.durable_identities(database), identities)
        self.assertEqual(rehearsal.receipt_rows(database), receipts)


class PublicationTest(unittest.TestCase):
    def test_final_record_is_absent_while_json_write_is_paused(self):
        for name, value in (("ownership.json", {"format": 1, "job_handle": 901}),
                            ("stop.json", {"format": 1, "stopped": False}),
                            ("stop.json", {"format": 1, "stopped": True})):
            with self.subTest(value=value), TemporaryDirectory() as temporary:
                path = Path(temporary) / name
                paused, resume = threading.Event(), threading.Event()
                dump = json.dump

                def paused_dump(data, handle, **options):
                    handle.write("{")
                    handle.flush()
                    paused.set()
                    if not resume.wait(WAIT_SECONDS):
                        raise AssertionError("Publication fixture was not resumed")
                    handle.seek(0)
                    dump(data, handle, **options)

                with ThreadPoolExecutor(max_workers=1) as executor, \
                        patch.object(w.json, "dump", side_effect=paused_dump):
                    future = executor.submit(w._write_new, path, value)
                    try:
                        self.assertTrue(paused.wait(WAIT_SECONDS))
                        self.assertFalse(path.exists(), "Incomplete JSON became a final record")
                    finally:
                        resume.set()
                    future.result(timeout=WAIT_SECONDS)
                self.assertEqual(json.loads(path.read_text()), value)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_concurrent_publishers_have_one_winner_and_never_replace_it(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "record.json"
            barrier = threading.Barrier(2)
            link = os.link

            def publish(source, destination):
                barrier.wait(timeout=WAIT_SECONDS)
                link(source, destination)

            with ThreadPoolExecutor(max_workers=2) as executor, \
                    patch.object(w.os, "link", side_effect=publish):
                futures = [executor.submit(w._write_new, path, {"publisher": number})
                           for number in range(2)]
                outcomes = []
                for future in futures:
                    try:
                        future.result(timeout=WAIT_SECONDS)
                        outcomes.append("won")
                    except FileExistsError:
                        outcomes.append("lost")
            self.assertCountEqual(outcomes, ["won", "lost"])
            before = path.read_bytes()
            with self.assertRaises(FileExistsError):
                w._write_new(path, {"publisher": "replacement"})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_write_flush_close_sync_and_publication_faults_leave_no_final_record(self):
        for fault in ("create", "write", "flush", "close", "sync", "publish", "interrupt"):
            with self.subTest(fault=fault), TemporaryDirectory() as temporary:
                path = Path(temporary) / "record.json"
                actual_open = Path.open

                @contextmanager
                def open_file(candidate, *arguments, **options):
                    if fault == "create":
                        raise OSError("injected create failure")
                    with actual_open(candidate, *arguments, **options) as handle:
                        proxy = Mock(wraps=handle)
                        if fault in ("write", "flush"):
                            getattr(proxy, fault).side_effect = OSError(f"injected {fault} failure")
                        yield proxy
                    if fault == "close":
                        raise OSError("injected close failure")

                with ExitStack() as stack:
                    stack.enter_context(patch.object(Path, "open", open_file))
                    if fault == "sync":
                        stack.enter_context(patch.object(w.os, "fsync", side_effect=OSError("injected sync failure")))
                    if fault == "publish":
                        stack.enter_context(patch.object(w.os, "link", side_effect=OSError("injected publish failure")))
                    if fault == "interrupt":
                        stack.enter_context(patch.object(w.json, "dump", side_effect=KeyboardInterrupt))
                    with self.assertRaises(KeyboardInterrupt if fault == "interrupt" else OSError):
                        w._write_new(path, {"stopped": True})
                self.assertFalse(path.exists())
                self.assertEqual(list(path.parent.iterdir()), [])

    def test_cleanup_failure_surfaces_without_removing_final_or_foreign_files(self):
        for published in (False, True):
            with self.subTest(published=published), TemporaryDirectory() as temporary:
                path = Path(temporary) / "record.json"
                foreign = path.parent / "unrelated.tmp"
                foreign.write_text("foreign")
                with ExitStack() as stack:
                    unlink = stack.enter_context(patch.object(Path, "unlink", autospec=True,
                                                              side_effect=OSError("injected cleanup failure")))
                    if not published:
                        stack.enter_context(patch.object(w.os, "link",
                                                         side_effect=OSError("injected publication failure")))
                    with self.assertRaisesRegex(OSError, "cleanup failure") as caught:
                        w._write_new(path, {"stopped": False})
                self.assertEqual(foreign.read_text(), "foreign")
                leftovers = [entry for entry in path.parent.iterdir()
                             if entry not in (path, foreign)]
                self.assertEqual(len(leftovers), 1)
                unlink.assert_called_once_with(leftovers[0])
                self.assertEqual(json.loads(leftovers[0].read_text()), {"stopped": False})
                if published:
                    self.assertEqual(json.loads(path.read_text()), {"stopped": False})
                else:
                    self.assertFalse(path.exists())
                    self.assertRegex(str(caught.exception.__context__), "publication failure")
                leftovers[0].unlink()

    def test_temporary_name_collision_never_deletes_unowned_file(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "record.json"
            token = Mock(hex="fixed")
            foreign = path.with_name(".record.json.fixed.tmp")
            foreign.write_text("foreign")
            with patch.object(w.uuid, "uuid4", return_value=token):
                with self.assertRaises(FileExistsError):
                    w._write_new(path, {"stopped": True})
            self.assertFalse(path.exists())
            self.assertEqual(foreign.read_text(), "foreign")

    def test_interruption_at_link_leaves_final_absent_or_complete(self):
        for linked in (False, True):
            with self.subTest(linked=linked), TemporaryDirectory() as temporary:
                path = Path(temporary) / "stop.json"
                link = os.link

                def interrupted_link(source, destination):
                    self.assertFalse(destination.exists())
                    self.assertEqual(json.loads(source.read_text()), {"stopped": False})
                    if linked:
                        link(source, destination)
                    raise KeyboardInterrupt

                with patch.object(w.os, "link", side_effect=interrupted_link):
                    with self.assertRaises(KeyboardInterrupt):
                        w._write_new(path, {"stopped": False})
                if linked:
                    self.assertEqual(json.loads(path.read_text()), {"stopped": False})
                    self.assertEqual(list(path.parent.iterdir()), [path])
                else:
                    self.assertEqual(list(path.parent.iterdir()), [])


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.native = Mock()
        self.native.exited.return_value = False
        self.row = {"pid": 42, "parent": 21, "created": 134402913978617619,
                    "executable_hash": w.digest("fixture.exe"),
                    "arguments_hash": w.digest("private-marker")}
        self.original = w.Original(self.native, 42, 900, self.row["created"], dict(self.row))

    def test_exact_native_filetime_and_only_cim_microsecond_loss(self):
        for delta in (-10, -9, 0, 9, 10):
            with self.subTest(delta=delta):
                result = self.original.compare([dict(self.row, created=self.row["created"] + delta)])
                self.assertEqual(result["classification"], "active-match")
                self.assertEqual(result["native_created_filetime"], self.row["created"])
        for delta in (-11, 11, 10_000):
            with self.subTest(delta=delta):
                self.assertEqual(self.original.compare([
                    dict(self.row, created=self.row["created"] + delta)])["classification"], "changed")

    def test_changed_missing_ambiguous_stale_and_query_error_are_not_authority(self):
        for field in ("pid", "parent", "created", "executable_hash", "arguments_hash"):
            with self.subTest(field=field):
                changed = dict(self.row)
                changed[field] = changed[field] + 100 if isinstance(changed[field], int) else w.digest("other")
                self.assertEqual(self.original.compare([changed])["classification"], "changed")
                changed[field] = None
                self.assertEqual(self.original.compare([changed])["classification"], "unavailable")
        self.assertEqual(self.original.compare([])["classification"], "unavailable")
        self.assertEqual(self.original.compare([self.row, self.row])["classification"], "ambiguous")
        result = self.original.compare([], query_error="private-error-marker")
        self.assertEqual(result["classification"], "query-error")
        self.assertNotIn("private", json.dumps(result))

    def test_original_exit_wins_over_stale_cim_but_never_selects_current_pid(self):
        self.native.exited.return_value = True
        reused = dict(self.row, created=self.row["created"] + 10000, parent=100)
        for rows in ([], [reused], [self.row, reused]):
            with self.subTest(rows=rows):
                result = self.original.compare(rows, query_error="query failed")
                self.assertEqual(result["classification"], "original-exit-proven")
                self.assertTrue(result["original_handle_signaled"])
        self.native.assert_has_calls([unittest.mock.call.exited(900)] * 3)
        self.assertNotIn("stop_authorized", result)

    def test_partial_capture_releases_handle_and_rejects_reuse(self):
        self.native.open.return_value = 900
        self.native.created.return_value = self.row["created"]
        for rows in ([], [self.row, self.row], [dict(self.row, pid=999)],
                     [dict(self.row, created=self.row["created"] + 100)]):
            self.native.close.reset_mock()
            with self.subTest(rows=rows), self.assertRaises(w.OwnershipError):
                w.Original.capture(self.native, 42, lambda pids: rows)
            self.native.close.assert_called_once_with(900)
        with self.assertRaises(w.OwnershipError):
            w.Original.capture(self.native, 42, lambda pids: [self.row],
                               expected=dict(self.row, created=self.row["created"] - 1))

    def test_cleanup_failure_is_visible_not_a_success_receipt(self):
        self.native.open.return_value = 900
        self.native.created.return_value = self.row["created"]
        self.native.close.side_effect = w.OwnershipError("close failed")
        with self.assertRaisesRegex(w.OwnershipError, "close failed"):
            w.Original.capture(self.native, 42, lambda pids: [])

    def test_suspended_root_handles_close_even_when_termination_or_wait_fails(self):
        for termination_failed in (False, True):
            with self.subTest(termination_failed=termination_failed):
                native = Mock()

                def check(result, operation):
                    if not result:
                        raise w.OwnershipError(operation)
                    return result

                def create(*arguments):
                    process = arguments[-1]._obj
                    process.process, process.thread, process.pid = 400, 401, 42
                    return True

                native.check.side_effect = check
                native.api.CreateProcessW.side_effect = create
                native.api.AssignProcessToJobObject.return_value = False
                native.api.TerminateProcess.return_value = not termination_failed
                native.wait.side_effect = w.OwnershipError("cleanup wait failed")
                job = w.Job.__new__(w.Job)
                job.native, job.handle, job.root = native, 123, None
                with self.assertRaises(w.OwnershipError):
                    job.launch([sys.executable, "-c", "pass"], {}, Path.cwd())
                self.assertEqual(native.close.call_args_list,
                                 [unittest.mock.call(400), unittest.mock.call(401)])

    def test_job_handle_cleanup_runs_even_if_completion_wait_is_interrupted(self):
        native = Mock()
        job = w.Job.__new__(w.Job)
        job.native, job.handle, job.root, job.port = native, 123, 400, 456
        job.wait_empty = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            job.close()
        self.assertEqual(native.close.call_args_list,
                         [unittest.mock.call(123), unittest.mock.call(400), unittest.mock.call(456)])
        self.assertIsNone(job.handle)
        self.assertIsNone(job.root)
        self.assertIsNone(job.port)

    def test_untrusted_diagnostic_fields_cannot_echo_command_or_credentials(self):
        unsafe = dict(self.row, executable_hash="raw-private-executable",
                      arguments_hash="raw-private-token")
        original = w.Original(self.native, 42, 900, self.row["created"], unsafe)
        result = original.compare([unsafe])
        self.assertEqual(result["classification"], "unavailable")
        self.assertNotIn("raw-private", json.dumps(result))

    def test_uninstrumented_record_refuses_before_task_control(self):
        with TemporaryDirectory() as temporary, patch.object(w, "_native"), patch.object(w, "task_control") as task:
            root = Path(temporary).resolve()
            receipt = root / "receipt.json"
            with self.assertRaisesRegex(w.OwnershipError, "uninstrumented"):
                w.stop(root / "deployment.json", {"server": {"port": 8000}}, {},
                       task="\\synthetic", record=root / "absent.json", receipt=receipt)
            task.assert_not_called()
            result = json.loads(receipt.read_text())
            self.assertFalse(result["stopped"])
            self.assertEqual(result["request_outcomes"], "transport-unknown")

    def test_supervise_verifies_task_action_forwards_package_and_refuses_record_reuse(self):
        for launcher in (False, True):
            with self.subTest(launcher=launcher), TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                database = root / "synthetic.sqlite3"
                database.touch()
                database.with_name(database.name + ".service.lock").touch()
                identity = dict(self.row, pid=os.getpid())
                original = w.Original(self.native, os.getpid(), 900, self.row["created"], identity)
                parent_identity = dict(self.row, pid=identity["parent"], parent=7,
                                       executable_hash=w.digest("venv-launcher.exe"))
                parent = w.Original(self.native, parent_identity["pid"], 899,
                                    self.row["created"], parent_identity)
                action = parent if launcher else original
                proof = {"engine_pid": action.pid, "action_executable_hash": action.expected["executable_hash"],
                         "action_arguments_hash": action.expected["arguments_hash"]}
                job = Mock(handle=901, root=902, identity="owned-fixture", root_identity=self.row)
                job.launch.return_value = 42
                job.wait_empty.return_value = 17

                def control(operation, **arguments):
                    return {"task": proof} if operation == "inspect" else {"listeners": []}

                config = {"server": {"port": 12345}}
                binary = root / "phalanx-server.exe"
                with patch.object(w, "_native", return_value=self.native), \
                        patch.object(w.Original, "capture", side_effect=[original, parent]), \
                        patch.object(w, "Job", return_value=job), \
                        patch.object(w, "task_control", side_effect=control):
                    code = w.supervise(root / "deployment.json", config,
                                       {"PHALANX_DB": str(database)}, task="\\synthetic",
                                       record=root / "record.json", go_binary=binary)
                    record = root / "record.json"
                    original_bytes = record.read_bytes()
                    for kind, content in (("valid", original_bytes),
                                          ("malformed", b'{"private-marker": invalid'), ("empty", b"")):
                        with self.subTest(content_kind=kind):
                            record.write_bytes(content)
                            with patch.object(w, "task_control") as retry_task, \
                                    patch.object(w, "Job") as retry_job, \
                                    patch.object(w.Original, "capture") as retry_capture:
                                for _ in range(2):
                                    with self.assertRaisesRegex(
                                            w.OwnershipError, "Ownership record already exists") as caught:
                                        w.supervise(root / "deployment.json", config,
                                                    {"PHALANX_DB": str(database)}, task="\\synthetic",
                                                    record=record, go_binary=binary)
                                    self.assertEqual(record.read_bytes(), content)
                                    message = str(caught.exception)
                                    self.assertIn("authorized operator", message)
                                    self.assertIn("new unused absolute path", message)
                                    self.assertIn("docs/windows-api-supervisor.md", message)
                                    self.assertNotIn(str(root), message)
                                    self.assertNotIn("private-marker", message)
                                    self.assertIsNone(caught.exception.diagnostic)
                                retry_task.assert_not_called()
                                retry_job.assert_not_called()
                                retry_capture.assert_not_called()
                command = job.launch.call_args.args[0]
                self.assertEqual(command[command.index("--go-binary") + 1], str(binary))
                self.assertEqual(code, 17)

    def test_relative_record_refuses_before_task_inspection_or_job_launch(self):
        record = Path("private-marker") / "record.json"
        with patch.object(w, "_native"), patch.object(w, "task_control") as task, \
                patch.object(w, "Job") as job, patch.object(w.Original, "capture") as capture:
            for _ in range(2):
                with self.assertRaisesRegex(w.OwnershipError, "new absolute ownership record") as caught:
                    w.supervise(Path("deployment.json"), {}, {}, task="\\synthetic",
                                record=record, go_binary=None)
                self.assertNotIn("already exists", str(caught.exception))
                self.assertNotIn("private-marker", str(caught.exception))
                self.assertIsNone(caught.exception.diagnostic)
            task.assert_not_called()
            job.assert_not_called()
            capture.assert_not_called()


    def test_postgres_supervision_records_storage_and_fences_deployment_lock(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            identity = dict(self.row, pid=os.getpid())
            original = w.Original(self.native, os.getpid(), 900, self.row["created"], identity)
            proof = {"engine_pid": original.pid,
                     "action_executable_hash": identity["executable_hash"],
                     "action_arguments_hash": identity["arguments_hash"]}
            job = Mock(handle=901, root=902, identity="owned-fixture", root_identity=self.row)
            job.launch.return_value = 42
            job.wait_empty.return_value = 0
            config_path = root / "deployment.json"
            lock = root / "deployment.json.service.lock"
            env = {"PHALANX_STORAGE": "postgres",
                   "PHALANX_POSTGRES_DSN": "postgres://u:private-marker@127.0.0.1/p"}

            def control(operation, **arguments):
                return {"task": proof} if operation == "inspect" else {"listeners": []}

            config = {"server": {"port": 12345}}
            with patch.object(w, "_native", return_value=self.native), \
                    patch.object(w.Original, "capture", side_effect=[original, original]), \
                    patch.object(w, "Job", return_value=job), \
                    patch.object(w, "task_control", side_effect=control):
                self.assertEqual(w.supervise(config_path, config, env, task="\\synthetic",
                                             record=root / "record.json",
                                             go_binary=root / "phalanx-server.exe"), 0)
            # The supervised `deploy run server` child takes this lock; supervision only probes it.
            self.assertTrue(lock.is_file())
            command = job.launch.call_args.args[0]
            self.assertEqual(command[command.index("run"):command.index("--go-binary")],
                             ["run", "--config", str(config_path), "server"])
            text = (root / "record.json").read_text()
            self.assertNotIn("private-marker", text)
            owned = json.loads(text)
            self.assertEqual(owned["storage"], "postgres")
            self.assertEqual(owned["database_path_hash"], w.digest(str(lock)))
            database = root / "synthetic.sqlite3"
            database.touch()
            for mismatched in ({"PHALANX_DB": str(database)}, dict(env, PHALANX_DB=str(database))):
                with self.subTest(env=sorted(mismatched)), \
                        patch.object(w, "_native", return_value=self.native), \
                        patch.object(w, "task_control") as task:
                    receipt = root / f"receipt-{len(mismatched)}.json"
                    with self.assertRaises(w.OwnershipError):
                        w.stop(config_path, config, mismatched, task="\\synthetic",
                               record=root / "record.json", receipt=receipt)
                    task.assert_not_called()

    def test_shared_engine_parent_never_substitutes_for_the_executable_action(self):
        identity = dict(self.row, pid=os.getpid())
        original = w.Original(self.native, os.getpid(), 900, self.row["created"], identity)
        parent_identity = dict(self.row, pid=identity["parent"], parent=7)
        parent = w.Original(self.native, parent_identity["pid"], 899, self.row["created"], parent_identity)
        proof = {"engine_pid": parent.pid, "action_executable_hash": w.digest("different-action.exe"),
                 "action_arguments_hash": identity["arguments_hash"]}
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            database = root / "synthetic.sqlite3"
            database.touch()
            with patch.object(w, "_native", return_value=self.native), \
                    patch.object(w.Original, "capture", side_effect=[original, parent]), \
                    patch.object(w, "Job") as job, \
                    patch.object(w, "task_control", return_value={"task": proof}):
                with self.assertRaisesRegex(w.OwnershipError, "not the proven executable action"):
                    w.supervise(root / "deployment.json", {"server": {"port": 12345}},
                                {"PHALANX_DB": str(database)}, task="\\synthetic",
                                record=root / "record.json", go_binary=None)
                job.assert_not_called()


class FakeScheduler:
    """Deterministic Task Scheduler model mirroring windows_task.ps1 match/disable/stop/excluded."""

    def __init__(self, *, fire_after=(), policy="IgnoreNew"):
        self.base = "<Task><Exec>api</Exec></Task>"
        self.enabled = True
        self.security = "owner-only"
        self.instances = ["instance-1"]
        self.launched = 1
        self.fire_after = set(fire_after)
        self.policy = policy
        self.operations = []
        self.listener = True
        self.on = {}
        # Task Scheduler may serialize a re-enabled flag differently from the original XML.
        self.flag_style = "omitted"

    def definition_hash(self, enabled=None):
        return w.digest(f"{self.base}|enabled={self.enabled if enabled is None else enabled}|{self.flag_style}")

    def proof(self):
        if len(self.instances) != 1:
            raise w.OwnershipError("Windows ownership query/control failed")
        return {"definition_hash": self.definition_hash(), "security_hash": w.digest(self.security),
                "instance": self.instances[0], "engine_pid": 3,
                "action_executable_hash": w.digest("python.exe"), "action_arguments_hash": w.digest("-m")}

    def match(self, expected):
        proof = self.proof()
        if proof == expected:
            return "original"
        if (not self.enabled and dict(proof, definition_hash=expected["definition_hash"]) == expected
                and self.definition_hash(enabled=True) == expected["definition_hash"]):
            return "disabled-original"
        return "changed"

    def trigger(self):
        if not self.enabled:
            return
        if self.policy == "Parallel" or not self.instances:
            self.launched += 1
            self.instances.append(f"instance-{self.launched}")

    def __call__(self, operation, **arguments):
        self.operations.append(operation)
        if operation in self.on:
            self.on.pop(operation)()
        expected = arguments.get("expected")
        if operation == "inspect":
            result = {"task": self.proof(), "authority_hash": w.digest(self.base),
                      "task_enabled": self.enabled}
            if expected is not None:
                result["match"] = self.match(expected)
        elif operation == "disable":
            if self.match(expected) == "changed":
                raise w.OwnershipError("Windows ownership query/control failed")
            self.enabled = False
            result = {"task": self.proof(), "task_disabled": True}
        elif operation == "stop":
            if self.proof() != expected:
                raise w.OwnershipError("Windows ownership query/control failed")
            self.instances.pop()
            self.listener = False
            result = {}
        elif operation == "excluded":
            result = {"task_excluded": not self.instances,
                      "listeners": [{"pid": 9, "port": 12345}] if self.listener else []}
            if expected is not None:
                result["task_disabled_unchanged"] = (
                    not self.enabled and self.definition_hash() == expected["definition_hash"]
                    and w.digest(self.security) == expected["security_hash"])
        else:
            raise AssertionError(operation)
        if operation in self.fire_after:
            self.trigger()
        return result


class StopHarness:
    """Synthetic deployment, Win32 and scheduler doubles shared by stop/restart tests."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.config_path = self.root / "deployment.json"
        self.database = self.root / "synthetic.sqlite3"
        self.database.touch()
        self.database.with_name(self.database.name + ".service.lock").touch()
        self.env = {"PHALANX_DB": str(self.database)}
        self.receipts = 0

    def record(self, scheduler, storage="sqlite"):
        identity = {"pid": 11, "parent": 3, "created": 1, "executable_hash": w.digest("python.exe"),
                    "arguments_hash": w.digest("-m")}
        backend = (str(self.database) if storage == "sqlite"
                   else str(self.config_path.with_name(self.config_path.name + ".service.lock")))
        path = self.root / f"record-{storage}.json"
        path.write_text(json.dumps({
            "format": 1, "task_path": "\\synthetic", "task": scheduler.proof(), "supervisor": identity,
            "lineage": [{"identity": identity, "handle": 5}], "engine": {"identity": identity, "handle": 6},
            "job_handle": 7, "root_handle": 8, "root": dict(identity, pid=12), "root_pid": 12,
            "config_hash": w.digest(str(self.config_path)), "storage": storage,
            "database_path_hash": w.digest(backend), "port": 12345}))
        return path

    def stop(self, scheduler, record, env=None, record_dir=None):
        state = {"terminated": False}
        native = Mock()
        native.exited.side_effect = lambda handle: state["terminated"]
        native.member.return_value = True
        native.members.side_effect = lambda job: []
        native.check.side_effect = lambda ok, message: ok

        def terminate(job, code):
            state["terminated"] = True
            return 1

        native.api.TerminateJobObject.side_effect = terminate

        def original(*arguments, **options):
            return Mock(pid=12, handle=13, read=Mock(return_value={"classification": "active-match"}))

        self.receipts += 1
        receipt = self.root / f"stop-{self.receipts}.json"
        with patch.object(w, "_native", return_value=native), \
                patch.object(w.Original, "capture", side_effect=original), \
                patch.object(w.Original, "retained", side_effect=original), \
                patch.object(w, "task_control", side_effect=scheduler):
            try:
                result = w.stop(self.config_path, {"server": {"port": 12345}}, env or self.env,
                                task="\\synthetic", record=record, record_dir=record_dir,
                                receipt=receipt)
            except w.OwnershipError as error:
                result = json.loads(receipt.read_text())
                self.assertFalse(result["stopped"])
                self.assertEqual(result["failure"], str(error))
                return result
        self.assertEqual(json.loads(receipt.read_text()), result)
        return result


class TriggerRaceStopTest(StopHarness, unittest.TestCase):
    """Stop disables the exact task before stopping its instance so triggers cannot relaunch it."""

    def test_trigger_after_instance_stop_cannot_relaunch_the_disabled_task(self):
        for fire_after in (("inspect",), ("disable",), ("stop",), ("disable", "stop", "excluded")):
            with self.subTest(fire_after=fire_after):
                scheduler = FakeScheduler(fire_after=fire_after)
                result = self.stop(scheduler, self.record(scheduler))
                self.assertTrue(result["stopped"], result)
                self.assertTrue(result["task_disabled"])
                self.assertEqual(scheduler.instances, [])
                self.assertEqual(scheduler.launched, 1)
                self.assertFalse(scheduler.enabled, "Stopped task stays disabled until restart")
                order = [op for op in scheduler.operations if op != "inspect"]
                self.assertEqual(order, ["disable", "stop", "excluded"])
                self.assertEqual(result["disabled_task"]["instance"], "instance-1")
                self.assertNotEqual(result["disabled_task"]["definition_hash"], result["task"]["definition_hash"])

    def test_reenable_and_relaunch_after_stop_fails_exclusion(self):
        scheduler = FakeScheduler(fire_after=("stop",))
        record = self.record(scheduler)

        def reenable():
            scheduler.enabled = True
            scheduler.trigger()

        scheduler.on["excluded"] = reenable
        result = self.stop(scheduler, record)
        self.assertIn("exclusion is not proven", result["failure"])
        self.assertTrue(result["task_disabled"])
        self.assertTrue(result["task_stopped"])
        self.assertFalse(result["listener_excluded"])
        self.assertEqual(scheduler.launched, 2)

        scheduler = FakeScheduler()
        record = self.record(scheduler)
        scheduler.on["excluded"] = lambda: setattr(scheduler, "enabled", True)
        result = self.stop(scheduler, record)
        self.assertIn("re-enabled or changed after stop", result["failure"])
        self.assertFalse(result["listener_excluded"])

    def test_external_mutation_instance_replacement_or_parallel_instance_is_refused(self):
        mutations = {
            "definition": lambda s: setattr(s, "base", s.base + "<Hidden/>"),
            "disabled-and-edited": lambda s: (setattr(s, "enabled", False), setattr(s, "base", s.base + "x")),
            "security": lambda s: setattr(s, "security", "everyone"),
            "replacement": lambda s: s.instances.__setitem__(0, "instance-9"),
            "parallel": lambda s: s.instances.append("instance-2"),
        }
        for name, mutate in mutations.items():
            for phase in ("initial", "before-stop"):
                with self.subTest(mutation=name, phase=phase):
                    scheduler = FakeScheduler()
                    record = self.record(scheduler)
                    if phase == "initial":
                        mutate(scheduler)
                    else:
                        inspections = []

                        def before(scheduler=scheduler, mutate=mutate, inspections=inspections):
                            inspections.append(1)
                            if len(inspections) == 2:
                                mutate(scheduler)
                            else:
                                scheduler.on["inspect"] = before

                        scheduler.on["inspect"] = before
                    result = self.stop(scheduler, record)
                    self.assertFalse(result["task_disabled"])
                    self.assertFalse(result["task_stopped"])
                    self.assertNotIn("disable", scheduler.operations)
                    self.assertNotIn("stop", scheduler.operations)
                    self.assertEqual(scheduler.instances[0] if scheduler.instances else None,
                                     "instance-9" if name == "replacement" else "instance-1")

    def test_operator_predisabled_original_is_accepted_without_another_mutation(self):
        scheduler = FakeScheduler(fire_after=("stop",))
        record = self.record(scheduler)
        scheduler.enabled = False
        result = self.stop(scheduler, record)
        self.assertTrue(result["stopped"], result)
        self.assertEqual(result["task_match"], "disabled-original")
        self.assertEqual(scheduler.launched, 1)

    def test_partial_stop_after_disable_has_visible_receipt_and_exact_rerun(self):
        scheduler = FakeScheduler(fire_after=("disable",))
        record = self.record(scheduler)

        def fault():
            raise w.OwnershipError("Windows ownership query/control failed")

        scheduler.on["stop"] = fault
        result = self.stop(scheduler, record)
        self.assertTrue(result["task_disabled"])
        self.assertFalse(result["task_stopped"])
        self.assertEqual(scheduler.instances, ["instance-1"])
        self.assertFalse(scheduler.enabled)
        rerun = self.stop(scheduler, record)
        self.assertTrue(rerun["stopped"], rerun)
        self.assertEqual(rerun["task_match"], "disabled-original")
        self.assertEqual(scheduler.launched, 1)

    def test_shared_lock_semantics_hold_for_sqlite_and_postgres(self):
        postgres = {"PHALANX_STORAGE": "postgres",
                    "PHALANX_POSTGRES_DSN": "postgres://u:private-marker@127.0.0.1/p"}
        self.config_path.with_name(self.config_path.name + ".service.lock").touch()
        for storage, env in (("sqlite", self.env), ("postgres", postgres)):
            with self.subTest(storage=storage):
                scheduler = FakeScheduler(fire_after=("stop",))
                record = self.record(scheduler, storage)
                result = self.stop(scheduler, record, env)
                self.assertTrue(result["stopped"], result)
                self.assertTrue(result["shared_lock_released"])
                self.assertNotIn("private-marker", json.dumps(result))

                @contextmanager
                def held(path):
                    yield False

                scheduler = FakeScheduler(fire_after=("stop",))
                record = self.record(scheduler, storage)
                record.rename(record.with_name(f"held-{storage}.json"))
                with patch.object(w, "try_file_lock", held):
                    result = self.stop(scheduler, record.with_name(f"held-{storage}.json"), env)
                self.assertIn("Shared service lock is still owned", result["failure"])
                self.assertTrue(result["task_disabled"])
                self.assertTrue(result["listener_excluded"])
                self.assertFalse(result["shared_lock_released"])


class GenerationRestartTest(StopHarness, unittest.TestCase):
    """The unchanged task action restarts from a record directory, never by hand-minting a record."""

    POSTGRES = {"PHALANX_STORAGE": "postgres",
                "PHALANX_POSTGRES_DSN": "postgres://u:private-marker@127.0.0.1/p"}

    def setUp(self):
        super().setUp()
        self.directory = self.root / "generations"
        self.directory.mkdir()
        self.native = Mock()
        self.native.retired.return_value = True
        self.native.uptime.return_value = 10 ** 9
        self.pid = 500

    def supervise(self, scheduler, env=None, directory=None, record=None, listener=False):
        """Run one task-action invocation; the fake supervisor/engine lineage matches the task proof."""
        scheduler.listener = listener
        self.pid += 1
        identity = {"pid": self.pid, "parent": 3, "created": self.pid,
                    "executable_hash": w.digest("python.exe"), "arguments_hash": w.digest("-m")}
        supervisor = Mock(pid=self.pid, handle=900, created=self.pid, expected=identity)
        engine = Mock(pid=3, handle=899, created=1, expected=dict(identity, pid=3, parent=1))
        job = Mock(handle=901, root=902, identity="owned-fixture",
                   root_identity=dict(identity, pid=self.pid + 1000))
        job.launch.return_value = self.pid + 1000
        job.wait_empty.return_value = 0
        with patch.object(w, "_native", return_value=self.native), \
                patch.object(w.Original, "capture", side_effect=[supervisor, engine]), \
                patch.object(w, "Job", return_value=job) as created, \
                patch.object(w, "task_control", side_effect=scheduler):
            try:
                return w.supervise(self.config_path, {"server": {"port": 12345}}, env or self.env,
                                   task="\\synthetic", record=record,
                                   record_dir=self.directory if directory is None else directory,
                                   go_binary=None)
            finally:
                self.launched = created.called

    def records(self):
        return sorted(path.name for path in self.directory.iterdir() if path.name != "supervisor.lock")

    def generation(self, number):
        return json.loads((self.directory / f"generation-{number:08d}.json").read_text())

    def evidence(self):
        return {path.name: path.read_bytes() for path in self.directory.iterdir()
                if path.is_file() and path.name != "supervisor.lock"}

    def refused(self, pattern, scheduler, **options):
        before = self.evidence()
        with self.assertRaisesRegex(w.OwnershipError, pattern) as caught:
            self.supervise(scheduler, **options)
        self.assertFalse(self.launched, "No API is launched on refusal")
        self.assertEqual(self.evidence(), before, "Existing evidence is preserved and nothing new is allocated")
        message = str(caught.exception)
        self.assertNotIn(str(self.root), message)
        self.assertNotIn("private-marker", message)
        return message

    def test_crash_logon_and_reboot_restart_allocates_successor_generations(self):
        for storage, env in (("sqlite", None), ("postgres", self.POSTGRES)):
            with self.subTest(storage=storage):
                for path in self.directory.iterdir():
                    path.unlink()
                self.config_path.with_name(self.config_path.name + ".service.lock").touch()
                scheduler = FakeScheduler()
                self.assertEqual(self.supervise(scheduler, env), 0)
                first = self.generation(1)
                self.assertEqual((first["generation"], first["predecessor"]), (1, None))
                self.assertEqual(first["storage"], storage)
                # The same unchanged action runs again after a crash, logon or reboot trigger.
                scheduler.instances = ["instance-2"]
                self.assertEqual(self.supervise(scheduler, env), 0)
                second = self.generation(2)
                digest = hashlib.sha256(
                    (self.directory / "generation-00000001.json").read_bytes()).hexdigest()
                self.assertEqual(second["predecessor"], {"generation": 1, "record_sha256": digest,
                                                         "supervisor_exited": True, "root_exited": True,
                                                         "rebooted": False})
                self.native.retired.assert_any_call(first["supervisor"]["pid"], first["supervisor"]["created"])
                self.native.retired.assert_any_call(first["root"]["pid"], first["root"]["created"])
                self.assertEqual(self.generation(1), first, "Predecessor evidence is never rewritten")
                self.assertEqual(self.records(), ["generation-00000001.json", "generation-00000002.json"])
                self.assertNotIn("private-marker", json.dumps(second))

    def test_running_or_unprovable_predecessor_refuses_without_launch(self):
        scheduler = FakeScheduler()
        self.supervise(scheduler)
        self.native.retired.return_value = False
        self.refused("still running", scheduler)
        self.native.retired.side_effect = [True, False]
        self.refused("still running", scheduler)
        self.native.retired.side_effect = w.OwnershipError(
            "Predecessor process state unavailable (Windows error 5)")
        self.refused("state unavailable", scheduler)
        self.native.retired.side_effect = None
        self.native.retired.return_value = True
        self.refused("listener is already in use", scheduler, listener=True)

        @contextmanager
        def held(path):
            yield path.name != "synthetic.sqlite3.service.lock"

        with patch.object(w, "try_file_lock", held):
            self.refused("still owns the shared service lock", scheduler)
        self.supervise(scheduler)
        self.assertEqual(self.generation(2)["predecessor"]["generation"], 1)

    def test_reboot_proof_survives_unopenable_reused_pids_but_never_skips_same_boot_proof(self):
        scheduler = FakeScheduler()
        self.supervise(scheduler)
        self.assertEqual(self.generation(1)["uptime_ms"], 10 ** 9)
        denied = w.OwnershipError("Predecessor process state unavailable (Windows error 5)")
        self.native.retired.side_effect = denied
        # Same boot (uptime not lower, e.g. fast startup): access denied still refuses.
        self.native.uptime.return_value = 10 ** 9 + 1
        self.refused("state unavailable", scheduler)
        # Lower uptime proves a reboot ended both recorded processes despite reused PIDs.
        self.native.uptime.return_value = 60_000
        self.native.retired.reset_mock()
        self.supervise(scheduler)
        self.native.retired.assert_not_called()
        self.assertTrue(self.generation(2)["predecessor"]["rebooted"])
        self.assertEqual(self.generation(2)["uptime_ms"], 60_000)
        # A record without a trustworthy integer uptime gets no reboot shortcut.
        for forged in (None, True, "1"):
            with self.subTest(uptime=forged):
                for path in self.directory.iterdir():
                    if path.name != "supervisor.lock":
                        path.unlink()
                self.native.uptime.return_value = 10 ** 9
                self.native.retired.side_effect = None
                self.supervise(scheduler)
                path = self.directory / "generation-00000001.json"
                value = json.loads(path.read_text())
                value["uptime_ms"] = forged
                path.unlink()
                path.write_text(json.dumps(value))
                self.native.uptime.return_value = 1
                self.native.retired.side_effect = denied
                self.refused("state unavailable", scheduler)

    def test_parallel_or_ignorenew_instance_cannot_share_the_directory(self):
        scheduler = FakeScheduler(policy="Parallel")
        with w.try_file_lock(self.directory / "supervisor.lock") as acquired:
            self.assertTrue(acquired)
            with patch.object(w, "task_control") as task, patch.object(w.Original, "capture") as capture:
                message = self.refused("Another supervisor holds", scheduler)
                task.assert_not_called()
                capture.assert_not_called()
        self.assertIn("no API launched", message)
        self.assertEqual(self.records(), [])

    def test_unexpected_gap_malformed_or_foreign_directory_contents_fail_closed(self):
        scheduler = FakeScheduler()
        cases = {
            "Unexpected entry": lambda: (self.directory / "private-marker.txt").write_text("x"),
            "not contiguous": lambda: (self.directory / "generation-00000002.json").write_text("{}"),
            "unreadable": lambda: (self.directory / "generation-00000001.json").write_text(
                '{"private-marker": '),
            "different deployment": lambda: (self.directory / "generation-00000001.json").write_text(
                json.dumps(dict(self.generation_fixture(scheduler), port=1))),
        }
        for pattern, arrange in cases.items():
            with self.subTest(case=pattern):
                for path in self.directory.iterdir():
                    path.unlink()
                arrange()
                message = self.refused(pattern, scheduler)
                self.assertIn("docs/windows-api-supervisor.md", message)
        for path in self.directory.iterdir():
            path.unlink()
        (self.directory / "nested").mkdir()
        self.refused("Unexpected entry", scheduler)

    def generation_fixture(self, scheduler):
        self.supervise(scheduler)
        value = self.generation(1)
        (self.directory / "generation-00000001.json").unlink()
        return value

    def test_changed_task_authority_requires_operator_reestablishment(self):
        mutations = {
            "definition": lambda s: setattr(s, "base", s.base + "<Hidden/>"),
            "security": lambda s: setattr(s, "security", "everyone"),
        }
        for name, mutate in mutations.items():
            with self.subTest(mutation=name):
                for path in self.directory.iterdir():
                    path.unlink()
                scheduler = FakeScheduler()
                self.supervise(scheduler)
                mutate(scheduler)
                scheduler.flag_style = "explicit"  # A flag-only difference never excuses a change.
                self.assertIn("re-establish ownership", self.refused("changed since the predecessor", scheduler))
        with self.subTest(mutation="disabled-by-stop"):
            for path in self.directory.iterdir():
                path.unlink()
            scheduler = FakeScheduler()
            self.supervise(scheduler)
            scheduler.enabled = False
            self.refused("stays stopped until", scheduler)

    def test_stop_targets_newest_generation_and_reenable_restarts_without_new_path(self):
        scheduler = FakeScheduler()
        self.supervise(scheduler)
        scheduler.instances = ["instance-2"]
        self.supervise(scheduler)
        scheduler.listener = True
        scheduler.fire_after = {"stop"}
        result = self.stop(scheduler, None, record_dir=self.directory)
        self.assertTrue(result["stopped"], result)
        self.assertEqual(result["generation"], 2)
        self.assertFalse(scheduler.enabled, "Intentional stop stays stopped across triggers")
        self.assertEqual(scheduler.instances, [])
        self.assertNotIn(str(self.root), json.dumps(result))
        # Re-enabling restores the authorized definition even when Task Scheduler now serializes
        # the enable flag explicitly; the same action needs no new record path.
        scheduler.enabled = True
        scheduler.flag_style = "explicit"
        scheduler.fire_after = set()
        scheduler.trigger()
        self.assertEqual(self.supervise(scheduler), 0)
        self.assertEqual(self.generation(3)["predecessor"]["generation"], 2)

    def test_record_selection_is_exact_and_explicit(self):
        scheduler = FakeScheduler()
        for options, pattern in (({"record": self.root / "single.json"}, "exactly one"),
                                 ({"directory": Path("private-marker")}, "existing absolute"),
                                 ({"directory": self.root / "private-marker"}, "must already exist")):
            with self.subTest(options=sorted(options)), patch.object(w, "task_control") as task:
                with self.assertRaisesRegex(w.OwnershipError, pattern) as caught:
                    self.supervise(scheduler, **options)
                self.assertNotIn("private-marker", str(caught.exception))
                task.assert_not_called()
        self.assertFalse((self.root / "private-marker").exists())
        for options in ({"record": None, "record_dir": None},
                        {"record": self.root / "single.json", "record_dir": self.directory}):
            receipt = self.root / f"receipt-{len(str(options))}.json"
            with self.subTest(stop=sorted(k for k, v in options.items() if v)), \
                    patch.object(w, "_native"), patch.object(w, "task_control") as task:
                with self.assertRaisesRegex(w.OwnershipError, "exactly one"):
                    w.stop(self.config_path, {"server": {"port": 12345}}, self.env, task="\\synthetic",
                           receipt=receipt, **options)
                task.assert_not_called()
        import argparse
        from phalanx import deployment
        parser = argparse.ArgumentParser()
        deployment.add_deploy_command(parser.add_subparsers(dest="command"))
        base = ["deploy", "supervise", "--task", "\\synthetic"]
        parsed = parser.parse_args(base + ["--record-dir", str(self.directory)])
        self.assertEqual((parsed.record, parsed.record_dir), (None, self.directory))
        for arguments in (["--record", str(self.root / "a.json"), "--record-dir", str(self.directory)], []):
            with self.subTest(cli=len(arguments)), self.assertRaises(SystemExit), patch("sys.stderr"):
                parser.parse_args(base + arguments)


@unittest.skipUnless(os.name == "nt", "Win32 native-handle fixtures run in Windows CI")
class WindowsJobTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.native = w._native()

    def job(self):
        job = w.Job(self.native)
        self.stack.callback(job.close)
        return job

    def test_retired_distinguishes_live_exited_and_reused_process_identities(self):
        current = self.native.open(os.getpid())
        self.stack.callback(self.native.close, current)
        created = self.native.created(current)
        self.assertFalse(self.native.retired(os.getpid(), created))
        self.assertTrue(self.native.retired(os.getpid(), created + 1), "Different FILETIME is PID reuse")
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        handle = self.native.open(child.pid)
        try:
            child_created = self.native.created(handle)
            child.wait()
            self.assertTrue(self.native.retired(child.pid, child_created))
        finally:
            self.native.close(handle)
        # Once no handle keeps it, the exited process object is gone (or its PID reused).
        self.assertTrue(self.native.retired(child.pid, child_created))
        first = self.native.uptime()
        self.assertIs(type(first), int)
        self.assertGreater(first, 0)
        self.assertGreaterEqual(self.native.uptime(), first)

    def wait_file(self, path):
        deadline = time.monotonic() + WAIT_SECONDS
        while not path.exists():
            if time.monotonic() >= deadline:
                self.fail("Owned disposable fixture did not produce its readiness record")
            # Test readiness polling only, never a deployment stop delay.
            time.sleep(.02)
        return json.loads(path.read_text())

    def test_real_cmd_root_exits_before_owned_child_and_unrelated_process_survives(self):
        ready = self.root / "ready.json"
        script = self.root / "child.py"
        script.write_text(
            "import json,os,sys,threading\n"
            "from pathlib import Path\n"
            "Path(sys.argv[1]).write_text(json.dumps({'pid':os.getpid()}))\n"
            "threading.Event().wait()\n", encoding="utf-8")
        batch = self.root / "root.cmd"
        batch.write_text('@echo off\nstart "" /b "' + sys.executable + '" "' + str(script)
                         + '" "' + str(ready) + '"\nexit /b 0\n', encoding="utf-8")
        unrelated = self.job()
        unrelated.launch([sys.executable, "-c", "import threading; threading.Event().wait()"],
                         dict(os.environ), self.root)
        unrelated_handle = unrelated.root
        job = self.job()
        job.launch([os.environ["ComSpec"], "/d", "/c", str(batch)], dict(os.environ), self.root)
        child = self.wait_file(ready)
        self.native.wait(job.root)
        self.assertTrue(self.native.exited(job.root))
        self.assertIn(child["pid"], self.native.members(job.handle))
        original = w.Original.capture(self.native, child["pid"], w._query)
        self.stack.callback(original.close)
        self.native.check(self.native.api.TerminateJobObject(job.handle, 1), "Stop synthetic Job")
        self.native.wait(original.handle)
        job.wait_empty()
        self.assertEqual(self.native.members(job.handle), [])
        self.assertFalse(self.native.exited(unrelated_handle))
        result = original.read(w._query)
        self.assertEqual(result["classification"], "original-exit-proven")

    def test_suspended_capture_failure_cannot_spawn_children_or_leak_job_members(self):
        marker = self.root / "should-not-exist"
        job = self.job()
        with patch.object(self.native, "image", side_effect=w.OwnershipError("partial capture")):
            with self.assertRaisesRegex(w.OwnershipError, "partial capture"):
                job.launch([sys.executable, "-c", "from pathlib import Path; Path(r'"
                            + str(marker) + "').touch()"], dict(os.environ), self.root)
        self.assertEqual(self.native.members(job.handle), [])
        self.assertFalse(marker.exists())

    def test_retain_duplicate_handle_after_natural_exit_and_query_race(self):
        job = self.job()
        job.launch([sys.executable, "-c", "pass"], dict(os.environ), self.root)
        source = self.native.open(os.getpid(), duplicate=True)
        self.stack.callback(self.native.close, source)
        copied = w.Original.retained(self.native, source, job.root, job.root_identity)
        self.stack.callback(copied.close)
        self.native.wait(job.root)
        stale = dict(job.root_identity, parent=999, created=job.root_identity["created"] + 1000)
        self.assertEqual(copied.compare([stale])["classification"], "original-exit-proven")
        self.assertEqual(copied.read(lambda pids: [])["classification"], "original-exit-proven")
        self.assertNotIn("TerminateProcess", str(copied.read(lambda pids: [])))

    def _real_handoff(self, *, cleanup_failure=False):
        record = self.root / "ownership.json"
        database = self.root / "synthetic.sqlite3"
        database.write_bytes(b"owned synthetic lock fixture; not a production database")
        database.with_name(database.name + ".service.lock").touch()
        config_path = self.root / "deployment.json"
        config_path.write_text("{}")
        worker = self.root / "supervisor.py"
        worker.write_text(
            "import json,os,sys\nfrom pathlib import Path\n"
            "sys.path.insert(0,sys.argv[1])\n"
            "from phalanx import windows_supervisor as w\n"
            "root=Path(sys.argv[2]); n=w._native(); j=w.Job(n)\n"
            "s=w.Original.capture(n,os.getpid(),w._query)\n"
            "dump=json.dump\n"
            "def paused_dump(value,handle,**options):\n"
            " handle.write('{'); handle.flush()\n"
            " print('publication-paused',flush=True)\n"
            " if sys.stdin.readline()!='publish\\n': raise RuntimeError('Fixture publication not resumed')\n"
            " handle.seek(0); dump(value,handle,**options)\n"
            "w.json.dump=paused_dump\n"
            "try:\n"
            " p=j.launch([sys.executable,'-c','import threading; threading.Event().wait()'],dict(os.environ),root)\n"
            " w._write_new(root/'ownership.json',{'format':1,'task_path':'\\\\synthetic',"
            "'task':{'fixture':'not-real-task-control'},'supervisor':s.expected,"
            "'lineage':[{'identity':s.expected,'handle':s.handle}],"
            "'engine':{'identity':s.expected,'handle':s.handle},"
            "'job_handle':j.handle,'root_handle':j.root,'root':j.root_identity,'root_pid':p,"
            "'config_hash':w.digest(str(root/'deployment.json')),"
            "'database_path_hash':w.digest(str(root/'synthetic.sqlite3')),'port':12345})\n"
            " j.wait_empty()\n"
            "finally:\n j.close(); s.close()\n", encoding="utf-8")
        process = subprocess.Popen([sys.executable, "-I", str(worker),
                                    str(Path(w.__file__).resolve().parents[1]), str(self.root)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        def cleanup():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=WAIT_SECONDS)
            process.stdin.close()
            process.stdout.close()

        self.stack.callback(cleanup)
        with ThreadPoolExecutor(max_workers=1) as executor:
            paused = executor.submit(process.stdout.readline)
            try:
                self.assertEqual(paused.result(timeout=WAIT_SECONDS), "publication-paused\n")
                self.assertFalse(record.exists(), "Original handoff exposed incomplete ownership")
            except BaseException:
                cleanup()
                raise
            finally:
                if process.poll() is None:
                    process.stdin.write("publish\n")
                    process.stdin.flush()
        owned = self.wait_file(record)
        real_control = w.task_control
        operations = []

        def control(operation, **arguments):
            if operation == "processes":
                return real_control(operation, **arguments)
            operations.append(operation)
            if operation == "stop":
                process.terminate()  # Exact owned Popen handle, not a task/engine or PID selection.
            if operation == "excluded":
                return {"task_excluded": process.poll() is not None, "listeners": [],
                        "task_disabled_unchanged": True}
            if operation == "disable":
                return {"task": owned["task"], "task_disabled": True}
            return {"task": owned["task"], "match": "original"}

        actual_close = w.Original.close
        failed = False

        def close(original):
            nonlocal failed
            actual_close(original)
            if cleanup_failure and not failed:
                failed = True
                raise w.OwnershipError("injected cleanup receipt failure")

        with patch.object(w, "task_control", side_effect=control), patch.object(w.Original, "close", close):
            if cleanup_failure:
                with self.assertRaisesRegex(w.OwnershipError, "cleanup receipt failure"):
                    w.stop(config_path, {"server": {"port": 12345}}, {"PHALANX_DB": str(database)},
                           task="\\synthetic", record=record, receipt=self.root / "stop.json")
                result = json.loads((self.root / "stop.json").read_text())
                self.assertFalse(result["stopped"])
            else:
                result = w.stop(config_path, {"server": {"port": 12345}}, {"PHALANX_DB": str(database)},
                                task="\\synthetic", record=record, receipt=self.root / "stop.json")
                self.assertTrue(result["stopped"], result)
        self.assertTrue(result["original_handles_exited"])
        self.assertTrue(result["job_empty"])
        self.assertEqual(operations.count("stop"), 1)
        self.assertEqual(json.loads((self.root / "stop.json").read_text()), result)

    def test_real_original_handle_handoff_survives_supervisor_stop(self):
        self._real_handoff()

    def test_stop_cleanup_failure_cannot_leave_a_success_receipt(self):
        self._real_handoff(cleanup_failure=True)

    def test_native_launch_and_partial_capture_do_not_leak_process_or_thread_handles(self):
        function = self.native.api.GetProcessHandleCount
        function.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        function.restype = ctypes.c_int

        def count():
            value = ctypes.c_ulong()
            self.native.check(function(self.native.api.GetCurrentProcess(), ctypes.byref(value)), "Count own handles")
            return value.value

        # Exclude one-time process-global Win32/Python launch initialization.
        warmup = w.Job(self.native)
        try:
            warmup.launch([sys.executable, "-c", "pass"], dict(os.environ), self.root)
            warmup.wait_empty()
        finally:
            warmup.close()
        before = count()
        for fail in (False, True, False, True):
            job = w.Job(self.native)
            try:
                if fail:
                    with patch.object(self.native, "image", side_effect=w.OwnershipError("capture fault")):
                        with self.assertRaises(w.OwnershipError):
                            job.launch([sys.executable, "-c", "pass"], dict(os.environ), self.root)
                else:
                    job.launch([sys.executable, "-c", "pass"], dict(os.environ), self.root)
                    job.wait_empty()
            finally:
                job.close()
        self.assertEqual(count(), before)


if __name__ == "__main__":
    unittest.main()
