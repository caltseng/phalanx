"""Finished Claude Code writers are closed on the next wake, and nothing else ever is."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from phalanx import claude_close, claude_code, shift, shift_archive, shift_cli, tool_path

from fixtures import SharedServerFixture, git
from shift_fixtures import ShiftRepositoryFixture
import test_shift_archive

SESSION = "44ef2d3c-0000-4000-8000-000000000001"
CLIENT_PID = 4242


class ClaudeCloseTest(ShiftRepositoryFixture, SharedServerFixture, unittest.TestCase):
    prepare_repository = test_shift_archive.ShiftArchiveTest.prepare_repository
    ended_writer = test_shift_archive.ShiftArchiveTest.ended_writer

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.remote = cls.source.parent / "origin.git"
        git(cls.source.parent, "clone", "-q", "--bare", "--shared", str(cls.source), str(cls.remote))

    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.running = {CLIENT_PID: (1, f"claude --session-id {SESSION}")}

    def finished(self, *, entrypoint="cli", **options):
        """A writer whose report is stored, with its transcript on this host."""
        self.captain, self.item_id, self.worktree = self.ended_writer(session=SESSION, **options)
        self.transcript = claude_code.transcript_path(self.worktree.resolve(), SESSION)
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        self.transcript.write_text(json.dumps({
            "type": "user", "sessionId": SESSION, "cwd": str(self.worktree.resolve()), "entrypoint": entrypoint,
            "message": {"role": "user", "content": claude_code.prompt("nonce-1")}}) + "\n", encoding="utf-8")

    def client(self, name=None, **changes):
        idle = (datetime.now(UTC) - timedelta(hours=1)).timestamp() * 1000
        entry = {"pid": CLIENT_PID, "sessionId": SESSION, "kind": "interactive", "entrypoint": "cli",
                 "status": "idle", "statusUpdatedAt": idle, **changes}
        path = self.home / "sessions" / f"{name or entry['pid']}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(entry), encoding="utf-8")
        return path

    def sweep(self):
        return claude_close.close_finished(self.api, self.config, self.charter, self.captain)

    def sweep_with(self, running=None):
        """Sweep over synthetic processes; return the result and the close requests made."""
        with (mock.patch.object(claude_close, "processes", return_value=self.running if running is None else running),
              mock.patch.object(claude_close, "_wait_until_closed"),
              mock.patch.object(claude_close, "_close_terminal") as close):
            return self.sweep(), close

    def record(self):
        return shift_archive.archive_status(self.api, SESSION)["record"]

    def assert_kept(self, reason, *, running=None, recorded=False):
        result, close = self.sweep_with(running)
        close.assert_not_called()
        self.assertEqual((result["closed"], result["to_archive"]), ([], []))
        kept, = result["kept_open"]
        self.assertRegex(kept["reason"], reason)
        self.assertEqual(self.record() is not None, recorded, self.record())

    def start_client(self):
        """A real process with its own console on Windows, hidden so that no window appears."""
        options = {}
        if os.name == "nt":
            startup = subprocess.STARTUPINFO()
            startup.dwFlags, startup.wShowWindow = subprocess.STARTF_USESHOWWINDOW, subprocess.SW_HIDE
            options = {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": startup}
        process = subprocess.Popen([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(120)",
                                    "--session-id", SESSION], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, **options)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        process.stdout.readline()
        return process

    def test_finished_terminal_writer_really_closes_and_keeps_its_files(self):
        self.finished()
        process = self.start_client()
        self.client(pid=process.pid)
        result = self.sweep()
        self.assertEqual([row["session_id"] for row in result["closed"]], [SESSION], result)
        process.wait(timeout=10)
        self.assertEqual(self.record()["outcome"], "archived")
        self.assertTrue(self.transcript.exists())
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(self.sweep(), {"closed": [], "to_archive": [], "kept_open": []})

    @unittest.skipUnless(os.name == "nt", "Windows consoles")
    def test_console_with_another_program_is_never_closed(self):
        process = self.start_client()
        script = Path(claude_close.__file__).with_name("windows_console.py")
        checked = json.loads(subprocess.run([sys.executable, "-I", str(script), str(process.pid), "--close", "1"],
                                            capture_output=True, text=True, timeout=60).stdout)
        self.assertEqual(checked["reason"], "its terminal also runs other programs")
        self.assertNotIn("close_sent", checked)
        time.sleep(0.5)
        self.assertIsNone(process.poll())

    @unittest.skipUnless(os.name == "nt", "Windows consoles")
    def test_windows_terminal_window_must_hold_only_this_console(self):
        from phalanx import windows_console

        terminal, console = 10, 11
        classes = {terminal: windows_console.TERMINAL, console: windows_console.PSEUDO,
                   12: windows_console.PSEUDO, 20: windows_console.TERMINAL, 21: windows_console.PSEUDO}
        owners = {console: terminal, 12: terminal, 21: 20}

        def inspect(windows, counts="1 1", listed=True):
            user, kernel = mock.Mock(), mock.Mock()
            user.GetClassNameW.side_effect = lambda window, name, _: setattr(name, "value", classes[window])
            user.GetAncestor.side_effect = lambda window, _: owners.get(window, window)
            user.EnumWindows.side_effect = lambda visit, _: [visit(window, 0) for window in windows] and listed
            kernel.GetConsoleWindow.return_value = console
            kernel.GetConsoleProcessList.side_effect = lambda members, _: members.__setitem__(0, CLIENT_PID) or 1
            with mock.patch.object(windows_console.subprocess, "run", return_value=mock.Mock(stdout=counts)):
                return windows_console.inspect(user, kernel, CLIENT_PID)

        alone = inspect([terminal, console, 20, 21])
        self.assertNotIn("reason", alone)
        self.assertEqual((alone["window"], alone["processes"]), (terminal, [CLIENT_PID]))
        # A zoomed pane leaves one visible tab and pane, but its neighbor's console is still there.
        for doubt in (inspect([terminal, console, 12]), inspect([terminal, console], listed=False),
                      inspect([terminal, console], "2 1"), inspect([terminal, console], "1 2"),
                      inspect([terminal, console], "")):
            self.assertIn("tabs", doubt["reason"])

    def test_session_resumed_after_the_process_list_is_not_recorded_as_ended(self):
        self.finished()
        self.client()
        with mock.patch.object(claude_close, "processes", side_effect=[{}, self.running]):
            result = self.sweep()
        self.assertIn("changed during its checks", result["kept_open"][0]["reason"])
        self.assertIsNone(self.record())

    def test_only_this_sessions_own_processes_may_share_its_window(self):
        running = {1: (0, "explorer"), 2: (1, "my shell"), 3: (2, f"launcher claude --session-id {SESSION}"),
                   4: (3, f"claude --session-id {SESSION}"), 5: (4, "tool"), 6: (5, "helper"), 7: (2, "other tab")}
        self.assertEqual(claude_close._terminal_processes(SESSION, 4, running), {3, 4, 5, 6})

    def test_any_doubt_about_the_session_keeps_it_open(self):
        self.finished()
        cases = (
            ({"status": "busy"}, None, "busy, not idle"),
            ({"status": "waiting"}, None, "waiting, not idle"),
            ({"status": "shell"}, None, "shell, not idle"),
            ({"status": None}, None, "unknown state"),
            ({"statusUpdatedAt": None}, None, "not idle"),
            ({"statusUpdatedAt": time.time() * 1000}, None, "last two minutes"),
            ({"kind": "sdk"}, None, "not started in a terminal"),
            ({}, {CLIENT_PID: (1, "claude --session-id another")}, "does not match"),
            ({"sessionId": "another"}, None, "lists no client"),
        )
        for changes, running, reason in cases:
            with self.subTest(reason=reason, changes=changes):
                self.client(**changes)
                self.assert_kept(reason, running=running)
        self.client()
        extra = self.client("extra", pid=7)
        self.assert_kept("more than one client")
        extra.write_text("{partial", encoding="utf-8")
        self.assert_kept("could not be read")
        extra.unlink()
        self.transcript.write_text("{}\n", encoding="utf-8")
        self.assert_kept("does not start with a Phalanx writer kickoff")
        self.transcript.unlink()
        self.assert_kept("No single transcript")

    def test_session_that_starts_working_during_the_checks_is_kept(self):
        self.finished()
        self.client()
        check = claude_close.archive_check

        def busy(*args, **options):
            self.client(status="busy")
            return check(*args, **options)

        with mock.patch.object(claude_close, "archive_check", side_effect=busy):
            self.assert_kept("busy, not idle")

    def test_unsaved_work_is_kept_and_reported_once(self):
        self.finished()
        self.client()
        (self.worktree / "unsaved.txt").write_text("work\n", encoding="utf-8")
        self.assert_kept("local changes", recorded=True)
        first = self.record()
        self.assertEqual(first["outcome"], "blocked")
        self.assert_kept("local changes", recorded=True)
        self.assertEqual(self.record(), first)
        (self.worktree / "unsaved.txt").unlink()
        result, close = self.sweep_with()
        close.assert_called_once()
        self.assertEqual(len(result["closed"]), 1)
        self.assertEqual(self.record()["outcome"], "archived")

    def test_unfinished_and_rebound_writers_are_kept(self):
        self.finished()
        self.client()
        real = self.api

        def altered(change):
            def api(route, **options):
                response = real(route, **options)
                if options.get("method") is None:
                    change(route, response)
                return response
            return api

        def failed(route, response):
            if route == f"/v1/items/{self.item_id}":
                response["execution"]["state"]["status"] = "failed"

        def rerun(route, response):
            if route == f"/v1/items/{self.item_id}":
                response["execution"]["id"] = "newer"

        def active(route, response):
            if route.startswith("/v1/session-archives"):
                response["active"] = True

        def replaced(route, response):
            if route.startswith("/v1/session-archives"):
                response["writers"][0]["id"] = "other"

        for change, reason in ((failed, "did not complete"), (rerun, "run again"),
                               (active, "active or different"), (replaced, "active or different")):
            with self.subTest(change=change.__name__), mock.patch.object(self, "api", altered(change)):
                self.assert_kept(reason)

    def test_window_that_cannot_be_closed_is_reported_once(self):
        self.finished()
        self.client()
        refused = claude_close.KeepOpen("Close its terminal by hand: two tabs", record=True)
        for _ in range(2):
            with (mock.patch.object(claude_close, "processes", return_value=self.running),
                  mock.patch.object(claude_close, "_close_terminal", side_effect=refused),
                  mock.patch.object(claude_close, "archive_result", wraps=shift_archive.archive_result) as receipt):
                self.assertIn("two tabs", self.sweep()["kept_open"][0]["reason"])
        receipt.assert_not_called()
        self.assertEqual(self.record()["outcome"], "blocked")
        flag, = [flag for flag in self.api("/v1/flags")["flags"] if flag.get("session_id") == SESSION]
        self.assertIn("two tabs", flag["reason"])

    def test_writer_that_already_ended_is_recorded_without_a_close(self):
        self.finished()
        for running in ({}, {1: (0, "init")}):  # A killed client leaves its record behind.
            result, close = self.sweep_with(running)
            close.assert_not_called()
        self.assertEqual(result, {"closed": [], "to_archive": [], "kept_open": []})
        self.assertIn("already ended", self.record()["reason"])

    def test_background_writer_is_stopped_and_never_removed(self):
        self.finished()
        log, script = self.home / "calls.txt", self.home / "client.py"
        script.write_text(f"import sys\nopen({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n", encoding="utf-8")
        self.config["claude_code"] = [sys.executable, str(script)]
        self.client(kind="bg", jobId="deadbeef")
        self.assert_kept("does not match the recorded session")
        self.assertFalse(log.exists())
        self.client(kind="bg", jobId=SESSION[:8])
        with mock.patch.object(tool_path, "_temporary_roots", return_value=set()):
            result, close = self.sweep_with()
        close.assert_not_called()
        self.assertEqual(len(result["closed"]), 1, result)
        self.assertEqual(log.read_text(), f"stop {SESSION[:8]}\n")

    def app_writer(self, **client):
        self.finished(entrypoint="claude-desktop")
        return self.client(entrypoint="claude-desktop", hostSessionId="local_app", **client)

    def archive_flags(self):
        return [flag for flag in self.api("/v1/flags")["flags"] if flag.get("session_id") == SESSION]

    def assert_listed(self, app_session_id="local_app", **options):
        """Listing neither closes the session nor records a receipt, so it repeats until the Captain acts."""
        before = self.record()
        for _ in range(2):
            result, close = self.sweep_with(**options)
            close.assert_not_called()
            self.assertEqual(result, {"closed": [], "kept_open": [], "to_archive": [{
                "session_id": SESSION, "item_id": self.item_id, "worktree": str(self.worktree.resolve()),
                "app_session_id": app_session_id}]})
        self.assertEqual(self.record(), before)

    def test_finished_app_session_is_listed_until_its_archive_is_recorded(self):
        client = self.app_writer()
        self.assert_listed()
        self.assertEqual(self.archive_flags(), [])
        client.unlink()  # The app stops idle clients, so then only the folder identifies the session.
        self.assert_listed(None, running={1: (0, "init")})
        shift_archive.archive_result(self.api, SESSION, "archived", "archive_session confirmed it", "creator")
        self.assertEqual(self.sweep_with()[0], {"closed": [], "to_archive": [], "kept_open": []})
        self.assertEqual(self.archive_flags(), [])

    def test_app_session_already_archived_or_missing_is_reconciled_without_a_flag(self):
        self.app_writer().unlink()
        self.assert_listed(None, running={1: (0, "init")})
        shift_archive.archive_check(self.api, self.config, self.charter, SESSION, "creator",
                                    native_archived="No open app session has this folder")
        self.assertEqual(self.record()["outcome"], "archived")
        self.assertEqual(self.sweep_with()[0], {"closed": [], "to_archive": [], "kept_open": []})
        self.assertEqual(self.archive_flags(), [])

    def test_refused_app_archive_is_recorded_and_never_listed_again(self):
        self.app_writer()
        self.assert_listed()
        shift_archive.archive_result(self.api, SESSION, "refused", "The owner declined", "creator")
        self.assertEqual(self.sweep_with()[0], {"closed": [], "to_archive": [], "kept_open": []})
        self.assertEqual(self.record()["outcome"], "refused")
        self.assertIn("The owner declined", self.archive_flags()[0]["reason"])

    def test_app_session_in_doubt_is_held(self):
        self.app_writer()
        app = {"entrypoint": "claude-desktop", "hostSessionId": "local_app"}
        for changes, reason in (({"status": "busy"}, "busy, not idle"), ({"status": "waiting"}, "waiting, not idle"),
                                ({"statusUpdatedAt": time.time() * 1000}, "last two minutes"),
                                ({"entrypoint": "cli"}, "outside the app")):
            with self.subTest(reason=reason):
                self.client(**{**app, **changes})
                self.assert_kept(reason)
        self.client(**app)
        with mock.patch.object(claude_code, "_same_path", return_value=False):
            self.assert_kept("did not run in its item's worktree")
        (self.worktree / "unsaved.txt").write_text("work\n", encoding="utf-8")
        self.assert_kept("local changes", recorded=True)
        self.assertTrue(self.archive_flags())
        (self.worktree / "unsaved.txt").unlink()
        self.assert_listed()

    def test_app_session_whose_worktree_is_gone_is_held_without_a_flag(self):
        self.app_writer().unlink()
        moved = self.worktree.rename(self.worktree.with_name("moved"))
        self.addCleanup(moved.rename, self.worktree)
        self.assert_kept("worktree is absent", running={1: (0, "init")})
        self.assertEqual(self.archive_flags(), [])

    def test_unfinished_app_session_is_held(self):
        self.app_writer()
        real = self.api

        def failed(route, **options):
            response = real(route, **options)
            if route == f"/v1/items/{self.item_id}":
                response["execution"]["state"]["status"] = "failed"
            return response

        with mock.patch.object(self, "api", failed):
            self.assert_kept("did not complete")

    def test_successor_lists_its_ended_claude_predecessors_app_writers(self):
        self.app_writer()
        shift.heartbeat(self.api, self.charter, self.captain, state="ended")
        # A cleanup-only wake of the ended Captain runs the same pass.
        self.assert_listed()
        self.captain = shift.start(self.api, self.charter, "successor", self.captain,
                                   config=self.config)["captain"]["id"]
        self.assertEqual(self.sweep_with()[0]["to_archive"], [])
        with mock.patch.dict(claude_close.PREFIX, {claude_code.RUNTIME: "creator"}):
            self.assert_listed()

    def test_successor_closes_its_ended_claude_predecessors_writers(self):
        self.finished()
        self.client()
        shift.heartbeat(self.api, self.charter, self.captain, state="ended")
        predecessor = self.captain
        self.captain = shift.start(self.api, self.charter, "successor", predecessor, config=self.config)["captain"]["id"]
        result, _ = self.sweep_with()
        # This predecessor is not a Claude Code Captain, so its sessions are left to their own runtime.
        self.assertEqual(result, {"closed": [], "to_archive": [], "kept_open": []})
        with mock.patch.dict(claude_close.PREFIX, {claude_code.RUNTIME: "creator"}):
            result, close = self.sweep_with()
        close.assert_called_once()
        self.assertEqual(len(result["closed"]), 1, result)

    def test_wake_closes_only_for_claude_captains_and_survives_a_failure(self):
        sweep = shift_cli._close_finished_writers
        with mock.patch.object(claude_close, "close_finished", side_effect=OSError("no list")) as close:
            for config in ({"runtime": "copilot-app"}, {"runtime": "codex"},
                           {"runtime": claude_code.RUNTIME, "workspace_read_only": True}):
                self.assertEqual(sweep(None, config, None, "captain"), {})
            close.assert_not_called()
            self.assertIn("no list", sweep(None, {"runtime": claude_code.RUNTIME}, None, "captain")
                          ["finished_writers"]["error"])


if __name__ == "__main__":
    unittest.main()
