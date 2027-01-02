"""`shift claude-captain`: config setup, one visible session, exact resume and owner-only trust."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from phalanx import claude_captain, claude_code, shift, shift_cli
from phalanx.api_client import APIError
from phalanx.charter import ShiftError, load_config

from fixtures import run_cli
from shift_fixtures import ShiftFixture

OTHER = "0123abcd-0123-4567-89ab-0123456789ab"


class ClaudeCaptainConfigTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.source, self.target = self.home / "captain.json", self.home / "captain claude.json"
        self.repositories = {"repo": {"checkout": "/c/repo", "base_branch": "main", "project_id": "p",
                                      "checks_environment": "checks"}}

    def write(self, **settings):
        self.source.write_text(json.dumps({
            "base_url": "http://127.0.0.1:1", "runtime": "copilot-app", "charter": "charter.toml",
            "worktrees": "/w", "repositories": self.repositories, "session_workspace": "ws", "account": "a",
            "codex_app_server": ["codex"], "validation_policy": "/v.json", "writer_stall_seconds": 60,
            "workspace_read_only": True, **settings}), encoding="utf-8")

    def test_new_config_keeps_mappings_and_drops_other_runtime_settings(self):
        self.write()
        before = self.source.read_bytes()
        self.assertEqual(set(claude_captain.create_config(self.target, self.source)),
                         {"session_workspace", "account", "codex_app_server"})
        config = load_config(self.target)
        self.assertEqual((config["runtime"], config["repositories"]), ("claude-code", self.repositories))
        self.assertEqual((config["validation_policy"], config["writer_stall_seconds"], config["workspace_read_only"]),
                         ("/v.json", 60, True))
        self.assertFalse({"session_workspace", "account", "codex_app_server", "shift_command"} & set(config))
        self.assertEqual(config.get("claude_code_terminal"),
                         claude_captain.WINDOWS_TERMINAL if os.name == "nt" else None)
        self.assertEqual(self.source.read_bytes(), before)

    def test_existing_file_is_never_overwritten(self):
        self.write()
        self.target.write_text("owner's file", encoding="utf-8")
        with self.assertRaisesRegex(ShiftError, "already exists"):
            claude_captain.create_config(self.target, self.source)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "owner's file")

    def test_shift_command_never_keeps_pointing_at_the_source_config(self):
        quoted = f'"{self.target}"'
        for command, work, expected in (
                (f"run shift --config {self.source}", None, f"run shift --config {quoted}"),
                (f'run shift --config "{self.source}" -v', None, f"run shift --config {quoted} -v"),
                (f"run shift --config {self.source}.bak", "py launch.py work", f"py launch.py shift --config {quoted}"),
                ("wrapper.ps1", "py launch.py work", f"py launch.py shift --config {quoted}"),
                ("wrapper.ps1", "custom-work", None)):
            with self.subTest(command=command, work=work):
                self.write(shift_command=command, **({"work_command": work} if work else {}))
                self.target.unlink(missing_ok=True)
                claude_captain.create_config(self.target, self.source)
                self.assertEqual(load_config(self.target).get("shift_command"), expected)


class ClaudeCaptainSessionTest(ShiftFixture, unittest.TestCase):
    RUNTIME = "claude-code"

    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.cwd = self.home / "captain"
        self.cwd.mkdir()
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        # Only the recorded Popen call would open a terminal; nothing is started here.
        process = mock.patch.object(claude_code, "subprocess")
        self.popen = process.start().Popen
        self.addCleanup(process.stop)
        self.config.update(claude_code=[sys.executable], claude_code_terminal=[sys.executable, "term"])
        self.path = self.home / "captain-claude.json"
        self.alive, self.process_check = set(), claude_captain._claude_process
        check = mock.patch.object(claude_captain, "_claude_process", side_effect=lambda pid: pid in self.alive)
        check.start()
        self.addCleanup(check.stop)

    def open(self, **options):
        return claude_captain.open_captain(self.api, self.config, self.path, "phx-command",
                                           **{"cwd": self.cwd, **options})

    def launched(self):
        """Return the client arguments and directory of the only terminal opened since the last call."""
        call, = self.popen.call_args_list
        self.popen.reset_mock()
        arguments = call.args[0][2:]
        # Every start, successor, resume and keeper recovery skips the startup question about Chrome.
        if arguments[1:]:  # Without arguments it only opens a trust prompt for the owner.
            self.assertEqual([part for part in arguments if "chrome" in part], ["--no-chrome"])
        return arguments, call.kwargs["cwd"]

    def transcript(self, session_id, *, at=None, cwd=None):
        path = claude_code.transcript_path(cwd or self.cwd, session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "sessionId": session_id, "cwd": str(cwd or self.cwd), "type": "user",
            "timestamp": (at or datetime.now(UTC)).isoformat(),
            "message": {"content": "kickoff"}}) + "\n", encoding="utf-8")

    def register(self, session_id, **options):
        return shift.start(self.api, self.charter, session_id, runtime="claude-code", **options)["captain"]

    @mock.patch.object(shift.codex_threads, "readiness", return_value={"blocker": None})
    def test_first_start_is_visible_has_no_parent_and_is_never_repeated(self, _readiness):
        codex = {**self.config, "runtime": "codex"}
        other = shift.start(self.api, self.charter, OTHER, runtime="codex", config=codex)["captain"]
        item = self.item()
        reserved = shift.launch(self.api, codex, self.charter, other["id"], item["id"])
        before = self.api(f"/v1/captains/{other['id']}")

        first = self.open()
        session_id = first["session_id"]
        arguments, cwd = self.launched()
        self.assertEqual((first["status"], cwd), ("starting", str(self.cwd)))
        self.assertEqual(arguments[:3], [sys.executable, "--session-id", session_id])
        self.assertFalse(claude_captain.HEADLESS & set(arguments))
        self.assertNotRegex(arguments[-1], r"[\"'\n\\]")
        kickoff = (self.home / "captain-claude.claude-captain.md").read_text(encoding="utf-8")
        self.assertIn(f"`phx shift start --session-ref {session_id}`", kickoff)
        self.assertIn("`phx shift` means `phx-command`", kickoff)

        # Waiting at a prompt, then running unregistered, then registered: one session throughout.
        self.assertEqual((self.open()["status"], self.open(resume=True)["status"]), ("pending", "pending"))
        self.transcript(session_id)
        self.assertEqual(self.open()["status"], "unregistered")
        captain = self.register(session_id)
        again = self.open()
        self.assertEqual((again["status"], again["session_id"], again["captain_id"]),
                         ("registered", session_id, captain["id"]))
        self.popen.assert_not_called()
        self.assertIsNone(captain["parent_id"])

        after = self.api(f"/v1/captains/{other['id']}")
        for field in ("state", "session_ref", "heartbeat_at", "successors", "open_intents", "pickup"):
            self.assertEqual(after[field], before[field], field)
        writer = self.api(f"/v1/operator/items/{item['id']}")["item"]["writer"]
        self.assertEqual((writer["id"], writer["captain_id"]), (reserved["writer"]["id"], other["id"]))
        self.assertTrue(Path(reserved["worktree"]).is_dir())

    def test_every_wake_timer_fires_before_its_captain_goes_stale(self):
        captain = self.register("timer-session")
        slowest_first = [least for least, _ in claude_captain.WAKE_TIMERS]
        self.assertEqual(slowest_first, sorted(slowest_first, reverse=True))
        self.assertEqual(slowest_first[-1], 0)
        guide = (Path(__file__).resolve().parents[1] / "docs" / "claude-code.md").read_text(encoding="utf-8")
        rows = re.findall(r"^\| (?:Under )?(\d+)[^|]* \| `([^`]+)` \| (\d+) minutes \| (\d+) minutes \|$", guide, re.MULTILINE)
        documented = {cron: (int(least), int(gap), int(window)) for least, cron, gap, window in rows}
        self.assertEqual(len(documented), len(claude_captain.WAKE_TIMERS))
        for least, cron in claude_captain.WAKE_TIMERS:
            with self.subTest(cron=cron):
                period = int(re.fullmatch(r"\*/(\d+) \* \* \* \*", cron)[1])
                # Claude Code runs a recurring task late by up to half its period and at most 30 minutes, except */5.
                gap = period + (0 if period == 5 else min(period / 2, 30))
                # The shortest wait that selects this timer also gets the shortest window from the real server.
                beat = shift.heartbeat(self.api, self.charter, captain["id"], wake=True, config=self.config,
                                       next_wake_seconds=max(least, 5) * 60)["captain"]
                window = (datetime.fromisoformat(beat["stale_at"])
                          - datetime.fromisoformat(beat["heartbeat_at"])).total_seconds() / 60
                self.assertLess(gap, window)
                self.assertEqual(documented[cron], (least or 30, gap, window))

    def test_every_captain_message_keeps_one_matched_wake_timer(self):
        rule = claude_captain.WAKE_TIMER_RULE
        for text in (claude_captain._kickoff("phx", "id", None), claude_captain._handoff_kickoff("k", "id"),
                     claude_captain._resume_text("phx")):
            self.assertEqual(text.count(rule), 1)
        for _, cron in claude_captain.WAKE_TIMERS:
            self.assertIn(f"`{cron}`", rule)
        self.assertIn("exactly one", rule)
        self.assertIn("`next_wake.minutes`", rule)
        self.assertIn("Once your shift has ended", rule)
        self.assertLess(rule.index("create the new task"), rule.index("confirm it in `CronList`"))
        self.assertLess(rule.index("confirm it in `CronList`"), rule.index("delete the old one"))

    def test_owner_choice_of_browser_tools_wins(self):
        self.config["claude_code"] = [sys.executable, "--chrome"]
        arguments = self.open()["argv"]
        self.assertEqual([part for part in arguments if "chrome" in part], ["--chrome"])

    def test_restart_repeats_the_same_session_only_when_attested(self):
        session_id = self.open()["session_id"]
        self.launched()
        self.assertEqual(self.open(restart=True)["session_id"], session_id)
        self.assertEqual(self.launched()[0][1:3], ["--session-id", session_id])

    def test_resume_reopens_the_exact_session_in_its_original_directory(self):
        session_id = self.open()["session_id"]
        self.launched()
        self.transcript(session_id)
        self.register(session_id)
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        record = self.home / "captain-claude.claude-captain.json"
        with mock.patch.object(claude_captain, "_client", return_value=("running", None)):
            self.assertEqual(self.open(resume=True)["status"], "registered")
        self.popen.assert_not_called()

        resumed = self.open(resume=True, cwd=elsewhere)
        arguments, cwd = self.launched()
        self.assertEqual((resumed["status"], arguments[1:3], cwd), ("resuming", ["--resume", session_id], str(self.cwd)))
        self.assertIn("don't run `phx shift start` again",
                      (self.home / "captain-claude.claude-captain.md").read_text(encoding="utf-8"))
        # A second resume waits until the first one records something.
        data = json.loads(record.read_text(encoding="utf-8"))
        record.write_text(json.dumps({**data, "requested_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat()}),
                          encoding="utf-8")
        self.assertEqual(self.open(resume=True)["status"], "pending")
        self.popen.assert_not_called()

    def test_captain_registered_by_hand_is_found_and_can_be_resumed(self):
        original = self.home / "original"
        original.mkdir()
        self.register(OTHER)
        with self.assertRaisesRegex(ShiftError, "no open Claude Code Captain"):
            self.open(resume=True)  # No transcript here: it belongs to another host.
        self.transcript(OTHER, cwd=original)
        self.assertEqual((self.open()["status"], self.open()["session_id"]), ("registered", OTHER))
        self.popen.assert_not_called()
        self.open(resume=True)
        arguments, cwd = self.launched()
        self.assertEqual((arguments[1:3], cwd), (["--resume", OTHER], str(original)))

    def test_ended_captain_gets_a_linked_replacement_unless_it_has_a_successor(self):
        session_id = self.open()["session_id"]
        self.launched()
        self.transcript(session_id)
        captain = self.register(session_id)
        shift.handoff(self.api, self.charter, captain["id"], "note", "phx-command")
        shift.heartbeat(self.api, self.charter, captain["id"], state="ended")
        # Its successor may be open but not registered yet, as in the keeper's rule.
        waiting = self.open()
        self.assertEqual((waiting["status"], waiting["captain_id"]), ("pending", captain["id"]))
        self.popen.assert_not_called()
        kickoff = self.home / "captain-claude.claude-captain.md"
        with mock.patch.object(claude_captain, "HANDOFF_SECONDS", 0):
            replacement = self.open()
        self.launched()
        self.assertNotEqual(replacement["session_id"], session_id)
        self.assertIn(f"--parent {captain['id']}", kickoff.read_text(encoding="utf-8"))
        # Repeating that start keeps its session and its predecessor.
        self.assertEqual(self.open(restart=True)["session_id"], replacement["session_id"])
        self.launched()
        self.assertIn(f"--parent {captain['id']}", kickoff.read_text(encoding="utf-8"))
        # A successor that the ended Captain started itself is found instead.
        (self.home / "captain-claude.claude-captain.json").write_text(
            json.dumps({"session_id": session_id, "cwd": str(self.cwd)}), encoding="utf-8")
        self.transcript(OTHER)
        self.register(OTHER, parent_id=captain["id"])
        self.assertEqual((self.open()["status"], self.open()["session_id"]), ("registered", OTHER))
        self.popen.assert_not_called()

    def hand_off(self, captain, note="note"):
        shift.handoff(self.api, self.charter, captain["id"], note, "phx-command")
        shift.heartbeat(self.api, self.charter, captain["id"], state="ended")

    def assert_waits_for_successor_of(self, captain):
        for options in ({}, {"resume": True}):
            waiting = self.open(**options)
            self.assertEqual((waiting["status"], waiting["captain_id"]), ("pending", captain["id"]))
        self.popen.assert_not_called()
        with mock.patch.object(claude_captain, "HANDOFF_SECONDS", 0):
            self.assertEqual(self.open()["status"], "starting")
        self.launched()
        self.assertIn(f"--parent {captain['id']}",
                      (self.home / "captain-claude.claude-captain.md").read_text(encoding="utf-8"))

    def test_later_rotation_waits_for_a_successor_this_command_never_opened(self):
        session_id = self.open()["session_id"]
        self.launched()
        self.transcript(session_id)
        first = self.register(session_id)
        self.hand_off(first)
        self.transcript(OTHER)
        second = self.register(OTHER, parent_id=first["id"])
        self.hand_off(second)
        self.assert_waits_for_successor_of(second)

    def test_replacement_never_inherits_an_ended_records_own_predecessor(self):
        session_id = self.open()["session_id"]
        self.launched()
        path = self.home / "captain-claude.claude-captain.json"
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "parent": "stale"}), encoding="utf-8")
        self.transcript(session_id)
        captain = self.register(session_id)
        self.hand_off(captain)
        # Its successor runs on another runtime, so this is an ordinary parentless start.
        shift.start(self.api, self.charter, OTHER, captain["id"], runtime="codex")
        self.assertEqual(self.open()["status"], "starting")
        self.launched()
        self.assertIn("You have no predecessor",
                      (self.home / "captain-claude.claude-captain.md").read_text(encoding="utf-8"))

    def test_captain_registered_by_hand_gets_the_same_handoff_wait(self):
        self.transcript(OTHER)
        captain = self.register(OTHER)
        self.hand_off(captain)
        self.assert_waits_for_successor_of(captain)

    def test_failed_or_headless_start_records_nothing(self):
        record = self.home / "captain-claude.claude-captain.json"
        for settings, reason in (({"claude_code_terminal": ["missing-terminal"]}, "claude_code_terminal executable"),
                                 ({"claude_code": [sys.executable, "-p"]}, "must be visible")):
            with self.subTest(reason), mock.patch.dict(self.config, settings), self.assertRaisesRegex(ShiftError, reason):
                self.open()
            self.assertFalse(record.exists())
        record.write_text("{partial", encoding="utf-8")
        with self.assertRaisesRegex(ShiftError, "inspect it before starting"):
            self.open()
        self.popen.assert_not_called()

    def test_app_mode_never_opens_a_terminal_captain(self):
        self.config["claude_code_launch"] = "app"
        result = self.open()
        self.assertEqual(result["status"], "not_started")
        self.assertIn("<your native session ID>", Path(result["kickoff"]).read_text(encoding="utf-8"))
        self.popen.assert_not_called()

    def client(self, session_id, pid=4242, start="1", *, alive=True):
        """Synthetic Claude Code client record, and which process IDs are running."""
        folder = self.home / "sessions"
        folder.mkdir(exist_ok=True)
        (folder / f"{pid}.json").write_text(json.dumps({"sessionId": session_id, "pid": pid, "procStart": start}),
                                            encoding="utf-8")
        self.alive.add(pid) if alive else self.alive.discard(pid)

    def crash(self, pid=4242, *, record_left=True):
        self.alive.discard(pid)
        if not record_left:
            (self.home / "sessions" / f"{pid}.json").unlink()

    def keep(self, **options):
        return self.open(cwd=None, keeper=True, **options)

    def later(self):
        """Let the keeper's ten minutes pass without waiting."""
        return mock.patch.object(claude_captain, "HANDOFF_SECONDS", 0)

    def started_captain(self, **options):
        """A registered Captain whose open client the keeper has seen."""
        session_id = self.open()["session_id"]
        self.launched()
        self.transcript(session_id)
        captain = self.register(session_id, **options)
        self.client(session_id)
        self.assertEqual(self.keep()["status"], "registered")
        return session_id, captain

    def kickoff(self):
        return (self.home / "captain-claude.claude-captain.md").read_text(encoding="utf-8")

    def test_process_check_treats_an_unanswered_lookup_as_running(self):
        for code, output, running in ((0, '"claude.exe","4242"', True), (0, "INFO: No tasks are running", False),
                                      (2, "", True)):
            with self.subTest(code=code, output=output), mock.patch.object(
                    claude_captain.subprocess, "run", return_value=mock.Mock(stdout=output, returncode=code)):
                self.assertEqual(self.process_check(4242), running)
        with mock.patch.object(claude_captain.subprocess, "run", side_effect=OSError):
            self.assertTrue(self.process_check(4242))

    def test_stop_needs_a_known_client_whose_process_is_gone(self):
        seen = {"pid": 4242, "start": "1"}
        self.assertEqual(claude_captain._client(OTHER)[0], "unknown")
        self.client(OTHER)
        self.assertEqual(claude_captain._client(OTHER), ("running", seen))
        self.crash()
        self.assertEqual(claude_captain._client(OTHER)[0], "stopped")
        self.crash(record_left=False)
        self.assertEqual((claude_captain._client(OTHER)[0], claude_captain._client(OTHER, seen)[0]),
                         ("unknown", "stopped"))
        # The same client moved to another session; another client reusing its process ID did not.
        self.client("another")
        self.assertEqual(claude_captain._client(OTHER, seen)[0], "unknown")
        self.client("another", start="2")
        self.assertEqual(claude_captain._client(OTHER, seen)[0], "stopped")
        # A record being rewritten may be this session's new client.
        (self.home / "sessions" / "77.json").write_text("{partial", encoding="utf-8")
        self.assertEqual(claude_captain._client(OTHER, seen)[0], "stopped")
        self.alive.add(77)
        self.assertEqual(claude_captain._client(OTHER, seen)[0], "unknown")

    @mock.patch.object(shift.codex_threads, "readiness", return_value={"blocker": None})
    def test_keeper_resumes_the_same_session_and_registration_after_a_crash(self, _readiness):
        codex = {**self.config, "runtime": "codex"}
        other = shift.start(self.api, self.charter, OTHER, runtime="codex", config=codex)["captain"]
        item = self.item()
        reserved = shift.launch(self.api, codex, self.charter, other["id"], item["id"])
        before = self.api(f"/v1/captains/{other['id']}")
        session_id, captain = self.started_captain()
        self.crash(record_left=False)
        self.assertEqual(self.keep()["status"], "registered")  # It may be reopened by hand right now.
        self.popen.assert_not_called()
        with self.later():
            self.assertEqual(self.keep()["status"], "resuming")
        arguments, cwd = self.launched()
        self.assertEqual((arguments[1:3], cwd), (["--resume", session_id], str(self.cwd)))
        self.assertFalse(claude_captain.HEADLESS & set(arguments))
        # A second keeper, before the session records anything, opens nothing.
        self.assertEqual(self.keep()["status"], "pending")
        self.popen.assert_not_called()
        self.assertEqual(self.api(f"/v1/captains/{captain['id']}")["successors"], [])
        # Another runtime's Captain, writer and worktree are untouched.
        after = self.api(f"/v1/captains/{other['id']}")
        self.assertEqual([after[key] for key in ("state", "heartbeat_at", "successors", "open_intents")],
                         [before[key] for key in ("state", "heartbeat_at", "successors", "open_intents")])
        writer = self.api(f"/v1/operator/items/{item['id']}")["item"]["writer"]
        self.assertEqual((writer["id"], writer["captain_id"]), (reserved["writer"]["id"], other["id"]))
        self.assertTrue(Path(reserved["worktree"]).is_dir())

    def assert_one_successor(self, captain, session_id):
        with self.later():
            replacement = self.keep()
            self.assertEqual(replacement["status"], "starting")
            arguments, cwd = self.launched()
            self.assertEqual((arguments[1], cwd), ("--session-id", str(self.cwd)))
            self.assertNotEqual(replacement["session_id"], session_id)
            self.assertIn(f"--parent {captain['id']}", self.kickoff())
            for _ in range(2):
                self.assertEqual(self.keep()["status"], "pending")
        self.popen.assert_not_called()
        return replacement["session_id"]

    def test_keeper_starts_one_successor_when_a_resume_never_comes_back(self):
        session_id, captain = self.started_captain()
        self.crash()
        with self.later():
            self.assertEqual(self.keep()["status"], "resuming")
        self.launched()
        self.assertEqual(self.keep()["status"], "pending")
        self.assert_one_successor(captain, session_id)

    def test_replaced_stale_captain_is_never_offered_for_resume(self):
        session_id, captain = self.started_captain()
        claude_code.transcript_path(self.cwd, session_id).unlink()
        self.crash()
        replacement = self.assert_one_successor(captain, session_id)
        self.transcript(session_id)
        self.transcript(replacement)
        successor = self.register(replacement, parent_id=captain["id"])
        record = self.home / "captain-claude.claude-captain.json"
        for recorded in (json.dumps({"session_id": session_id, "cwd": str(self.cwd)}), None):
            # The replaced Captain never ended; it is skipped whether or not it is the recorded one.
            record.write_text(recorded, encoding="utf-8") if recorded else record.unlink()
            found = self.open()
            self.assertEqual((found["status"], found["captain_id"]), ("registered", successor["id"]))
        self.open(resume=True)
        self.assertEqual(self.launched()[0][1:3], ["--resume", replacement])

    def test_missed_heartbeat_or_outage_alone_starts_nothing(self):
        session_id, _ = self.started_captain()
        api = self.api

        def stale(route, *arguments, **options):
            result = api(route, *arguments, **options)
            for row in result["captains"]:
                row.update(live=False, stale=True, heartbeat_at="2020-01-01T00:00:00+00:00")
            return result

        def unavailable(*arguments, **options):
            raise APIError("Phalanx API unavailable")

        with self.later(), mock.patch.object(self, "api", stale):
            self.assertEqual(self.keep()["status"], "registered")  # Its client is still open.
            path = self.home / "captain-claude.claude-captain.json"
            path.write_text(json.dumps({"session_id": session_id, "cwd": str(self.cwd)}), encoding="utf-8")
            self.crash(record_left=False)
            self.assertIn("can't prove", self.keep()["next"])  # Nobody saw its client.
            self.client(session_id, alive=False)
        with self.later(), mock.patch.object(self, "api", unavailable), self.assertRaises(APIError):
            self.keep()  # Even a stopped session waits for the API.
        self.popen.assert_not_called()

    def test_two_keepers_together_open_one_terminal(self):
        session_id, _ = self.started_captain()
        self.crash()
        path = self.home / "captain-claude.claude-captain.json"
        path.write_text(json.dumps({"session_id": session_id, "cwd": str(self.cwd)}), encoding="utf-8")
        self.transcript(session_id, at=datetime.now(UTC) - timedelta(hours=1))
        with ThreadPoolExecutor(2) as pool:
            # The lock orders them; the later one sees the first one's request.
            statuses = sorted(result["status"] for result in pool.map(lambda _: self.keep(), range(2)))
        self.assertEqual(statuses, ["pending", "resuming"])
        self.launched()

    def test_keeper_leaves_finished_shifts_alone_and_replaces_a_lost_successor(self):
        self.assertEqual(self.keep()["status"], "nothing_to_keep")  # It never makes a first start.
        session_id, captain = self.started_captain()
        self.hand_off(captain, "Stop condition met: the owner ended the run")
        self.crash()
        self.assertEqual(self.keep()["status"], "pending")
        with self.later():
            self.assertEqual(self.keep(charter_revision=self.charter["revision"])["status"], "nothing_to_keep")
            other = shift.start(self.api, self.charter, OTHER, runtime="codex")["captain"]
            self.assertEqual(self.keep(charter_revision="changed")["status"], "nothing_to_keep")  # Another one is live.
            self.popen.assert_not_called()
            shift.heartbeat(self.api, self.charter, other["id"], state="ended")
            self.assertEqual(self.keep(charter_revision="changed")["status"], "starting")
        self.launched()
        self.assertIn(f"--parent {captain['id']}", self.kickoff())

    def stopped_with_successor(self, *, end=True):
        """A Captain that left on an owner stop after its successor was opened but never registered."""
        _, captain = self.started_captain()
        handoff = shift.handoff(self.api, self.charter, captain["id"], "Stop condition met: owner", "phx-command")
        successor = self.open(handoff=handoff)["session_id"]
        self.launched()
        self.crash()
        if end:
            shift.heartbeat(self.api, self.charter, captain["id"], state="ended")
        return captain, successor

    def keep_current(self):
        with self.later():
            return self.keep(charter_revision=self.charter["revision"])

    def test_owner_stop_drops_an_unregistered_successor(self):
        record = self.home / "captain-claude.claude-captain.json"
        for case in ("never seen", "closed at once", "has transcript"):
            with self.subTest(case):
                captain, successor = self.stopped_with_successor()
                if case != "never seen":
                    self.client(successor, pid=5)
                    kept = self.keep_current()
                    self.assertEqual(kept["status"], "running")
                    self.assertIn("Stop condition met:", kept["next"])
                    self.assertTrue(record.exists())  # The only pointer to a session that is still open.
                    self.crash(5)
                if case == "has transcript":
                    self.transcript(successor)
                dropped = self.keep_current()
                self.assertEqual((dropped["status"], dropped["session_id"], dropped["captain_id"]),
                                 ("nothing_to_keep", successor, captain["id"]))
                self.assertIn("Stop condition met:", dropped["next"])
                self.assertFalse(record.exists())
                self.assertEqual(self.keep_current()["status"], "nothing_to_keep")
                self.popen.assert_not_called()
                for path in (self.home / "projects").glob("*/*.jsonl"):
                    path.unlink()

    def test_owner_stop_holds_while_its_captain_is_still_ending(self):
        captain, successor = self.stopped_with_successor(end=False)
        self.client(successor, pid=5, alive=False)
        self.assertEqual(self.keep_current()["status"], "nothing_to_keep")
        # The ending Captain's own check still finds that start instead of opening another.
        self.assertEqual(self.open(handoff={"captain": captain, "kickoff": "k", "session_name": "n"})["status"],
                         "pending")
        self.popen.assert_not_called()

    def test_captain_lost_while_ending_on_an_owner_stop_is_not_replaced(self):
        session_id, captain = self.started_captain()
        shift.handoff(self.api, self.charter, captain["id"], "Stop condition met: owner", "phx-command")
        self.crash()
        self.assertEqual(self.keep_current()["status"], "resuming")  # It may finish ending.
        self.assertEqual(self.launched()[0][1:3], ["--resume", session_id])
        for _ in range(2):
            self.assertEqual(self.keep_current()["status"], "registered")
        self.popen.assert_not_called()

    def test_changed_charter_lifts_the_stop_for_a_recorded_successor(self):
        _, successor = self.stopped_with_successor()
        self.client(successor, pid=5, alive=False)
        with self.later():
            self.assertEqual(self.keep(charter_revision="changed")["status"], "starting")
        self.assertEqual(self.launched()[0][1:3], ["--session-id", successor])

    def test_registered_successor_of_a_stopped_captain_is_kept(self):
        captain, successor = self.stopped_with_successor()
        self.transcript(successor)
        row = self.register(successor, parent_id=captain["id"])
        self.client(successor, pid=5)
        kept = self.keep_current()
        self.assertEqual((kept["status"], kept["captain_id"]), ("registered", row["id"]))
        self.popen.assert_not_called()
        self.crash(5)
        self.assertEqual(self.keep_current()["status"], "resuming")
        self.assertEqual(self.launched()[0][1:3], ["--resume", successor])

    def test_owner_start_after_a_stop_is_recovered_as_usual(self):
        current = {"charter_revision": self.charter["revision"]}
        for case in ("new start", "restart"):
            with self.subTest(case):
                if case == "new start":
                    _, captain = self.started_captain()
                    self.hand_off(captain, "Stop condition met: owner")
                    self.crash()
                    with self.later():
                        started = self.open(**current)["session_id"]
                else:
                    _, started = self.stopped_with_successor()
                    self.assertEqual(self.open(restart=True, **current)["session_id"], started)
                self.launched()
                self.assertEqual(self.keep(**current)["status"], "pending")
                self.client(started, pid=5, alive=False)
                self.assertEqual(self.keep_current()["status"], "starting")
                self.assertEqual(self.launched()[0][1:3], ["--session-id", started])
                self.transcript(started)
                self.assertEqual(self.keep_current()["status"], "resuming")
                self.assertEqual(self.launched()[0][1:3], ["--resume", started])
                self.assertEqual(self.keep(**current)["status"], "pending")
                for path in (self.home / "projects").glob("*/*.jsonl"):
                    path.unlink()
                (self.home / "captain-claude.claude-captain.json").unlink()

    def test_restart_never_reopens_a_session_that_has_no_pending_request(self):
        session_id = self.open()["session_id"]
        self.launched()
        self.transcript(session_id)
        # Claude Code lists no client for it, so an open terminal can't be ruled out.
        self.assertEqual(self.open(restart=True)["status"], "unregistered")
        self.register(session_id)
        self.assertEqual(self.open(restart=True)["status"], "registered")
        self.popen.assert_not_called()

    def test_keeper_recovers_an_unregistered_successor_with_its_parent(self):
        _, captain = self.started_captain()
        handoff = self.ending(captain)
        successor = self.open(handoff=handoff)["session_id"]
        self.launched()
        self.client(successor, pid=5)
        self.assertEqual(self.keep()["status"], "running")
        self.crash(5)
        self.assertEqual(self.keep()["status"], "pending")
        # It closed before recording anything. Its dead client's record must not cause a second repeat.
        with self.later():
            self.assertEqual([self.keep()["status"] for _ in range(3)], ["starting", "pending", "pending"])
        self.assertEqual(self.launched()[0][1:3], ["--session-id", successor])
        self.transcript(successor)
        with self.later():
            self.assertEqual(self.keep()["status"], "resuming")
        self.assertEqual(self.launched()[0][1:3], ["--resume", successor])
        self.assertIn(f"register with `--parent {captain['id']}`", self.kickoff())

    def test_replacement_is_dropped_once_its_predecessor_is_back_or_succeeded(self):
        for outcome in ("heartbeat", "client", "succeeded"):
            with self.subTest(outcome):
                session_id, captain = self.started_captain()
                self.crash()
                with self.later():
                    self.assertEqual(self.keep()["status"], "resuming")
                    self.launched()
                    replacement = self.keep()["session_id"]
                    self.launched()
                    self.assertIn("is `active` with a `heartbeat_at` later than", self.kickoff())
                    self.transcript(replacement)
                    self.client(replacement, pid=6)
                    self.assertEqual(self.keep()["status"], "running")
                    self.crash(6)
                    # A crashed Captain that merely still looks live does not stop its replacement.
                    self.assertTrue(self.api(f"/v1/captains/{captain['id']}")["live"])
                    self.assertEqual((self.keep()["status"], self.launched()[0][2]), ("resuming", replacement))
                    self.assertIn("is `active` with a `heartbeat_at` later than", self.kickoff())
                    self.transcript(replacement)
                    if outcome == "heartbeat":
                        shift.heartbeat(self.api, self.charter, captain["id"])
                        self.crash(record_left=False)
                    elif outcome == "client":
                        self.client(session_id)
                    else:
                        other = shift.start(self.api, self.charter, OTHER, captain["id"], runtime="codex")["captain"]
                    expected = "nothing_to_keep" if outcome == "succeeded" else "registered"
                    self.assertEqual(self.keep()["status"], expected)
                    if outcome != "succeeded":
                        found = self.open(restart=True)
                        self.assertEqual((found["status"], found["captain_id"]), ("registered", captain["id"]))
                    self.popen.assert_not_called()
                for ended in [captain["id"], *([other["id"]] if outcome == "succeeded" else [])]:
                    shift.heartbeat(self.api, self.charter, ended, state="ended")
                # Clear this host's synthetic sessions for the next case.
                for path in (self.home / "projects").glob("*/*.jsonl"):
                    path.unlink()
                (self.home / "captain-claude.claude-captain.json").unlink(missing_ok=True)

    def test_app_mode_restart_never_opens_a_terminal(self):
        _, captain = self.started_captain()
        self.config["claude_code_launch"] = "app"
        self.open(handoff=self.ending(captain))
        result = self.open(restart=True)
        self.assertEqual(result["status"], "not_started")
        self.assertIn(f"--parent {captain['id']}", self.kickoff())
        self.popen.assert_not_called()

    def ending(self, captain):
        return shift.handoff(self.api, self.charter, captain["id"], "note", "phx-command")

    def test_handoff_starts_one_successor_and_waits_for_its_own_wakes(self):
        session_id, captain = self.started_captain()
        with self.assertRaisesRegex(ShiftError, "still active"):
            self.open(handoff={"captain": {"id": captain["id"]}, "kickoff": "k", "session_name": "n"})
        handoff = self.ending(captain)
        started = self.open(cwd=None, handoff=handoff)
        arguments, cwd = self.launched()
        self.assertEqual((started["status"], cwd), ("starting", str(self.cwd)))
        self.assertEqual(arguments[1:3], ["--session-id", started["session_id"]])
        self.assertNotEqual(started["session_id"], session_id)
        self.assertIn(f"--session-ref {started['session_id']} --parent {captain['id']}", self.kickoff())
        self.assertIn("# Phalanx Captain", self.kickoff())
        # Retries and the keeper find that start, although the retiring Captain keeps waking on shift.
        shift.heartbeat(self.api, self.charter, captain["id"], wake=True)
        self.assertEqual([self.open(handoff=handoff)["status"], self.open()["status"], self.keep()["status"]],
                         ["pending"] * 3)
        self.transcript(started["session_id"])
        successor = self.register(started["session_id"], parent_id=captain["id"])
        for wakes, status in ((0, "registered"), (1, "registered"), (2, "ready")):
            if wakes:
                shift.heartbeat(self.api, self.charter, successor["id"], wake=True)
            checked = self.open(handoff=handoff)
            self.assertEqual((checked["status"], checked["captain_id"], checked["wake_count"]),
                             (status, successor["id"], wakes))
        self.popen.assert_not_called()
        self.assertEqual(self.api(f"/v1/captains/{captain['id']}")["state"], "active")
        self.assertEqual(self.ending(captain)["captain"]["state"], "ending")
        self.assertEqual(self.api(f"/v1/captains/{successor['id']}")["parent_id"], captain["id"])

    def go_stale(self, captain):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE captains SET heartbeat_at='2000-01-01T00:00:00+00:00' WHERE id=?", (captain["id"],))

    def test_captain_whose_successor_failed_stays_the_hosts_captain(self):
        session_id, captain = self.started_captain()
        handoff = self.ending(captain)
        failed = self.open(handoff=handoff)["session_id"]
        self.launched()
        self.transcript(failed)
        shift.heartbeat(self.api, self.charter, self.register(failed, parent_id=captain["id"])["id"], state="ended")
        # No command starts an unrelated second Captain, and the Captain itself never repeats the handoff.
        for found in (self.open(), self.keep()):
            self.assertEqual((found["status"], found["captain_id"]), ("registered", captain["id"]))
        self.assertEqual(self.open(handoff=handoff)["status"], "ended")
        self.popen.assert_not_called()
        # The keeper still recovers it after a crash.
        self.crash()
        self.go_stale(captain)
        with self.later():
            self.assertEqual((self.keep()["status"], self.launched()[0][2]), ("resuming", session_id))
        self.client(session_id)
        self.transcript(session_id)
        shift.heartbeat(self.api, self.charter, captain["id"], wake=True)
        # The owner's repeat is linked to it, and is itself started only once.
        again = self.open(handoff=handoff, restart=True)
        self.assertEqual(again["status"], "starting")
        self.assertIn(f"--parent {captain['id']}", self.kickoff())
        self.launched()
        self.assertEqual(self.open(handoff=handoff)["status"], "pending")
        self.popen.assert_not_called()

    def test_keeper_recovers_a_captain_lost_before_its_successor_registered(self):
        session_id, captain = self.started_captain()
        handoff = self.ending(captain)
        started = self.open(handoff=handoff)["session_id"]
        self.launched()
        self.assertEqual(self.keep()["status"], "pending")
        self.crash(record_left=False)
        self.go_stale(captain)
        with self.later():
            self.assertEqual((self.keep()["status"], self.launched()[0][2]), ("resuming", session_id))
        self.client(session_id)
        self.transcript(session_id)
        shift.heartbeat(self.api, self.charter, captain["id"], wake=True)
        self.assertEqual(self.keep()["status"], "registered")
        # Its next handoff check finds the same successor instead of opening another.
        checked = self.open(handoff=handoff)
        self.assertEqual((checked["status"], checked["session_id"]), ("pending", started))
        self.popen.assert_not_called()

    def opened_by_passes(self, passes):
        """Run keeper passes ten minutes apart while nothing that opens ever answers."""
        with self.later():
            statuses = [self.keep()["status"] for _ in range(passes)]
        opened = self.popen.call_count
        self.popen.reset_mock()
        return statuses, opened

    def test_keeper_opens_a_bounded_number_of_terminals_for_a_lost_retiring_captain(self):
        for launched, directory_left, expected in ((False, True, ["resuming", "starting"]),
                                                   (True, True, ["resuming"]),
                                                   (True, False, []), (False, False, ["starting"])):
            with self.subTest(successor_launched=launched, directory_left=directory_left):
                self.cwd = self.home / f"captain-{launched}-{directory_left}"
                self.cwd.mkdir()
                session_id, captain = self.started_captain()
                handoff = self.ending(captain)
                if launched:
                    waiting = self.open(handoff=handoff)["session_id"]
                    self.launched()
                self.crash()
                self.go_stale(captain)
                if not directory_left:
                    self.cwd.rmdir()
                statuses, opened = self.opened_by_passes(8)
                self.assertEqual((statuses, opened), (expected + ["pending"] * (8 - len(expected)), len(expected)))
                if launched:  # The successor that may still be waiting is never joined by another.
                    self.assertEqual(self.keep()["session_id"], waiting)
                self.assertEqual(self.api(f"/v1/captains/{captain['id']}")["successors"], [])
                shift.heartbeat(self.api, self.charter, captain["id"], state="ended")
                claude_code.transcript_path(self.cwd, session_id).unlink()
                self.path.with_name("captain-claude.claude-captain.json").unlink()

    def test_keeper_repeats_a_closed_successor_once_when_its_captain_never_comes_back(self):
        _, captain = self.started_captain()
        handoff = self.ending(captain)
        waiting = self.open(handoff=handoff)["session_id"]
        self.launched()
        self.assertIn("another successor that hasn't ended", self.kickoff())
        self.crash()
        self.go_stale(captain)
        self.client(waiting, pid=5151, alive=False)
        with self.later():
            self.assertEqual([self.keep()["status"] for _ in range(6)],
                             ["resuming", "pending", "starting"] + ["pending"] * 3)
        self.assertEqual(self.popen.call_args.args[0][3:5], ["--session-id", waiting])
        self.assertEqual(self.popen.call_count, 2)

    def test_captain_that_outlived_its_successor_is_recovered_each_time_it_worked_again(self):
        session_id, captain = self.started_captain()
        handoff = self.ending(captain)
        failed = self.open(handoff=handoff)["session_id"]
        self.launched()
        self.transcript(failed)
        successor = self.register(failed, parent_id=captain["id"])
        for _ in range(shift.SUCCESSOR_WAKES):
            shift.heartbeat(self.api, self.charter, successor["id"], wake=True)
        shift.heartbeat(self.api, self.charter, successor["id"], state="ended")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE captains SET heartbeat_at='1999-01-01T00:00:00+00:00' WHERE id=?", (successor["id"],))
        self.crash()
        self.go_stale(captain)
        with self.later():
            self.assertEqual((self.keep()["status"], self.launched()[0][2]), ("resuming", session_id))

    def test_handoff_check_lets_the_keeper_recover_its_captain_again(self):
        session_id, captain = self.started_captain()
        handoff = self.ending(captain)
        self.crash()
        self.go_stale(captain)
        with self.later():
            self.assertEqual([self.keep()["status"] for _ in range(3)], ["resuming", "starting", "pending"])
        self.popen.reset_mock()
        # The owner reopens the Captain by hand, and it checks its handoff.
        self.client(session_id)
        self.transcript(session_id)
        shift.heartbeat(self.api, self.charter, captain["id"], wake=True)
        self.assertEqual(self.open(handoff=handoff)["status"], "pending")
        self.crash()
        self.go_stale(captain)
        with self.later():
            self.assertEqual((self.keep()["status"], self.launched()[0][2]), ("resuming", session_id))

    def test_keeper_never_revives_a_captain_whose_successor_took_over(self):
        session_id, captain = self.started_captain()
        handoff = self.ending(captain)
        started = self.open(handoff=handoff)["session_id"]
        self.launched()
        self.transcript(started)
        successor = self.register(started, parent_id=captain["id"])
        self.crash()
        self.go_stale(captain)
        for _ in range(shift.SUCCESSOR_WAKES):
            shift.heartbeat(self.api, self.charter, successor["id"], wake=True)
        revision = self.charter["revision"]
        # It rotates on: only the newest Captain is this host's, although the first was never retired.
        shift.heartbeat(self.api, self.charter, successor["id"], handoff_note="note")
        self.transcript(OTHER)
        newest = self.register(OTHER, parent_id=successor["id"])
        shift.heartbeat(self.api, self.charter, successor["id"], state="ended")
        for recorded in (True, False):
            if not recorded:
                self.path.with_name("captain-claude.claude-captain.json").unlink()
            with self.later():
                found = self.keep(charter_revision=revision)
            self.assertEqual((found["status"], found["captain_id"]), ("registered", newest["id"]))
        shift.heartbeat(self.api, self.charter, newest["id"], state="ended", handoff_note="Stop condition met: done")
        with self.later():
            self.assertEqual([self.keep(charter_revision=revision)["status"] for _ in range(3)], ["nothing_to_keep"] * 3)
        self.popen.assert_not_called()

    def test_owner_stop_of_a_successor_never_revives_its_stale_predecessor(self):
        for wakes in (0, shift.SUCCESSOR_WAKES):
            with self.subTest(wakes=wakes):
                session_id, captain = self.started_captain()
                handoff = self.ending(captain)
                started = self.open(handoff=handoff)["session_id"]
                self.launched()
                self.transcript(started)
                successor = self.register(started, parent_id=captain["id"])
                self.crash()
                self.go_stale(captain)
                for _ in range(wakes):
                    shift.heartbeat(self.api, self.charter, successor["id"], wake=True)
                shift.heartbeat(self.api, self.charter, successor["id"], state="ended",
                                handoff_note="Stop condition met: done")
                with self.later():
                    self.assertEqual([self.keep(charter_revision=self.charter["revision"])["status"] for _ in range(3)],
                                     ["nothing_to_keep"] * 3)
                self.popen.assert_not_called()
                shift.heartbeat(self.api, self.charter, captain["id"], state="ended")
                for ended in (session_id, started):
                    claude_code.transcript_path(self.cwd, ended).unlink()
                self.path.with_name("captain-claude.claude-captain.json").unlink(missing_ok=True)

    def test_repeated_handoff_still_knows_the_retiring_captains_process(self):
        session_id, captain = self.started_captain()
        handoff = self.ending(captain)
        failed = self.open(handoff=handoff)["session_id"]
        self.launched()
        self.transcript(failed)
        shift.heartbeat(self.api, self.charter, self.register(failed, parent_id=captain["id"])["id"], state="ended")
        self.open(handoff=handoff, restart=True)
        self.launched()
        self.crash(record_left=False)
        self.go_stale(captain)
        with self.later():
            self.assertEqual((self.keep()["status"], self.launched()[0][2]), ("resuming", session_id))

    def test_app_reports_a_successor_that_ended_until_the_owner_repeats_the_handoff(self):
        _, captain = self.started_captain()
        handoff = self.ending(captain)
        self.config["claude_code_launch"] = "app"
        self.open(handoff=handoff)
        failed = self.register(OTHER, parent_id=captain["id"])
        shift.heartbeat(self.api, self.charter, failed["id"], state="ended")
        self.assertEqual(self.open(handoff=handoff)["status"], "ended")
        self.assertIn("start_session", self.open(handoff=handoff, restart=True))
        self.assertEqual(self.open(handoff=handoff)["status"], "pending")
        self.popen.assert_not_called()

    def test_app_handoff_returns_one_start_and_falls_back_only_when_refused(self):
        _, captain = self.started_captain()
        handoff = self.ending(captain)
        self.config["claude_code_launch"] = "app"
        offered = self.open(handoff=handoff)
        start = offered["start_session"]
        self.assertEqual((offered["status"], start["cwd"], start["use_worktree"]), ("not_started", str(self.cwd), False))
        self.assertIn("CLAUDE_CODE_SESSION_ID", self.kickoff())
        self.assertEqual(self.open(handoff=handoff)["status"], "pending")
        self.assertEqual(self.open(handoff=handoff, refused="no")["status"], "waiting")
        self.assertIn("start_session", self.open(handoff=handoff, restart=True))
        self.popen.assert_not_called()
        self.config["claude_code_launch"] = "app-or-terminal"
        self.assertEqual(self.open(handoff=handoff, refused="no")["status"], "starting")
        self.assertEqual(self.launched()[0][1], "--session-id")
        self.assertEqual(self.open(handoff=handoff, refused="no")["status"], "pending")
        # The app chose its own session ID; its registration names the predecessor.
        self.register(OTHER, parent_id=captain["id"])
        self.assertEqual(self.open(handoff=handoff)["status"], "registered")
        self.popen.assert_not_called()

    def test_keeper_opens_a_terminal_with_the_explicit_fallback(self):
        session_id, _ = self.started_captain()
        self.crash()
        self.config["claude_code_launch"] = "app-or-terminal"
        with self.later():
            result = self.keep()
        self.assertEqual((result["status"], result["session_id"]), ("resuming", session_id))
        self.launched()

    def test_restart_of_an_abandoned_start_finds_a_captain_registered_by_hand(self):
        abandoned = self.open()["session_id"]
        self.launched()
        self.transcript(OTHER)
        captain = self.register(OTHER)
        for options in ({"restart": True}, {}):
            found = self.open(**options)
            self.assertEqual((found["status"], found["captain_id"]), ("registered", captain["id"]))
        self.popen.assert_not_called()
        # While the recorded session is open, it is the one reported.
        self.client(abandoned)
        self.assertEqual(self.open()["session_id"], abandoned)

    def test_command_checks_the_new_options(self):
        handoff = self.home / "handoff.json"
        handoff.write_text(json.dumps({"captain": {"id": "x"}, "kickoff": "k"}), encoding="utf-8")
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        for options, reason in ((["--keeper", "--handoff", str(handoff)], "without it"),
                                (["--refused", "no", "--handoff", str(handoff)], "uses the app"),
                                (["--handoff", str(handoff)], "no session_name")):
            with self.subTest(reason):
                result = run_cli(["shift", "--config", str(self.path), "claude-captain", *options])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
        kept = run_cli(["shift", "--config", str(self.path), "claude-captain", "--keeper"])
        self.assertEqual(json.loads(kept.stdout)["captain"]["status"], "nothing_to_keep", kept.stderr)
        self.popen.assert_not_called()

    def test_command_creates_the_config_lists_trust_and_opens_only_the_prompts_asked_for(self):
        checkout = self.config["repositories"]["repo"]["checkout"]
        self.claude_readiness.return_value = {"blocker": None, "repository_trust": {"repo": "untrusted"}}
        source = self.home / "captain.json"
        source.write_text(json.dumps({**self.config, "runtime": "copilot-app"}), encoding="utf-8")

        def command(*options):
            result = run_cli(["shift", "--config", str(self.path), "claude-captain", "--cwd", str(self.cwd), *options])
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        refused = run_cli(["shift", "--config", str(self.path), "claude-captain"])
        self.assertIn("pass --from", refused.stderr)
        created = command("--from", str(source))
        self.assertEqual((created["config"]["created"], created["captain"]["status"]), (True, "starting"))
        self.assertEqual(created["missing_trust"], [{"repository": "repo", "checkout": checkout, "state": "untrusted"}])
        self.assertEqual(self.launched()[0][1], "--session-id")
        written = self.path.read_bytes()
        repeated = command("--from", str(source), "--open-trust")
        self.assertEqual((repeated["config"]["created"], repeated["captain"]["status"]), (False, "pending"))
        self.assertEqual(repeated["captain"]["session_id"], created["captain"]["session_id"])
        self.assertEqual(self.launched(), ([sys.executable], checkout))
        self.assertEqual(self.path.read_bytes(), written)
        # Without a terminal, as on a first macOS or Linux run, the folders are still listed.
        config = json.loads(written)
        del config["claude_code_terminal"]
        self.path.write_text(json.dumps(config), encoding="utf-8")
        manual = command("--open-trust")
        self.assertEqual((manual["opened_trust_prompts"], len(manual["missing_trust"])), ([], 1))
        self.assertIn("run `claude`", manual["trust_next"])
        self.popen.assert_not_called()



class AppKeeperTest(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.path = self.home / "captain.json"
        self.cwd = self.home
        self.config = {"runtime": "claude-code", "claude_code_launch": "app", "repositories": {}}
        self.app_session = "local_aeeaada9-af8f-4999-98dc-51a02ea6d89b"
        self.app_link = f"claude://claude.ai/code/{self.app_session}"
        self.config["claude_code_app_captain"] = {"session_id": OTHER, "app_session": self.app_session,
                                                 "app_link": self.app_link}
        self.charter = {"revision": "current"}
        self.rows, self.flags, self.sessions = [], {}, {}
        self.client_status = ("unknown", None)
        self.enterContext(mock.patch.object(claude_captain, "_session", side_effect=self.sessions.get))
        self.enterContext(mock.patch.object(claude_captain, "_client", side_effect=lambda *_: self.client_status))
        self.popen = self.enterContext(mock.patch.object(claude_code, "start"))

    def api(self, route, body=None, *, method=None):
        if route.startswith("/v1/captains?"):
            return {"captains": [dict(row) for row in self.rows]}
        if route == "/v1/flags" and method is None:
            return {"flags": list(self.flags.values())}
        if route == "/v1/flags" and method == "PUT":
            self.flags[body["captain_id"]] = body
            return body
        if route == "/v1/flags/clear" and method == "POST":
            return {"cleared": self.flags.pop(body["captain_id"], None) is not None}
        self.fail(f"Unexpected keeper API call {method} {route}")

    def keep(self, **options):
        return claude_captain.open_captain(self.api, self.config, self.path, "phx-command", keeper=True, **options)

    def later(self):
        return mock.patch.object(claude_captain, "HANDOFF_SECONDS", 0)

    def transcript(self, session_id):
        self.sessions[session_id] = {"last_event_at": datetime.now(UTC).isoformat(), "cwd": str(self.cwd)}

    def register(self, session_id):
        row = {"id": "captain", "session_ref": f"claude-code://sessions/{session_id}", "state": "active",
               "live": True, "successors": [], "heartbeat_at": datetime.now(UTC).isoformat()}
        self.rows.append(row)
        return row

    def client(self):
        self.client_status = ("running", {"pid": 4242, "start": "1"})

    def crash(self):
        self.client_status = ("stopped", None)

    def started_captain(self):
        self.transcript(OTHER)
        row = self.register(OTHER)
        self.client()
        self.keep()
        return OTHER, row

    def test_app_keeper_posts_one_owner_notice_for_the_exact_stopped_session(self):
        session_id, captain = self.started_captain()
        self.crash()
        self.config["claude_code_launch"] = "app"
        with self.later(), mock.patch.object(self, "api", wraps=self.app_status(stale=True)) as api:
            result = self.keep()
            self.assertEqual(self.keep(), result)
        self.assertEqual((result["status"], result["session_id"]), ("owner_action", session_id))
        self.assertEqual(result["reopen_candidate"]["heartbeat_at"], captain["heartbeat_at"])
        writes = [call.args[1] for call in api.call_args_list if call.kwargs.get("method") == "PUT"]
        notice, = writes
        self.assertTrue(notice["notify_owner"])
        self.assertIn(session_id, notice["recovery"])
        self.assertIn(self.app_link, notice["recovery"])
        self.assertIn(captain["id"], notice["recovery"])
        self.assertIn("CronList, keep exactly one recurring wake", notice["recovery"])
        self.assertIn("writer bindings", notice["recovery"])
        self.assertIn(result["reopen_candidate"]["message"], notice["recovery"])
        self.popen.assert_not_called()
        # A heartbeat after reopening clears that notice without changing the registration.
        self.client_status = ("running", {"pid": 4243, "start": "2"})
        recovered = self.keep()
        self.assertEqual((recovered["status"], recovered["session_id"], recovered["captain_id"]),
                         ("registered", session_id, captain["id"]))
        self.assertFalse(any(flag["kind"] == notice["kind"] for flag in self.api("/v1/flags")["flags"]))

    def app_status(self, *, stale=False, stop=False):
        api = self.api

        def observed(route, *args, **kwargs):
            result = api(route, *args, **kwargs)
            for row in result.get("captains", []):
                row["live"] = not stale
                if stop:
                    row.update(state="ending", handoff_note="Stop condition met: owner stopped.",
                               charter_revision=self.charter["revision"])
            return result

        return observed

    def test_app_keeper_leaves_the_native_idle_check_and_message_to_the_app(self):
        self.config["claude_code_launch"] = "app"
        self.transcript(OTHER)
        captain = self.register(OTHER)
        self.client()
        self.assertNotIn("wake_candidate", self.keep())  # Still live.
        with mock.patch.object(self, "api", self.app_status(stale=True)):
            self.assertNotIn("wake_candidate", self.keep())  # Still recording recent work.
            with self.later():
                result = self.keep()
        self.assertEqual((result["captain_id"], result["session_id"]), (captain["id"], OTHER))
        self.assertEqual(result["app_session"], self.app_session)
        self.assertIn("already working", result["wake_candidate"]["message"])
        self.assertFalse(any(flag["notify_owner"] for flag in self.api("/v1/flags")["flags"]))
        self.popen.assert_not_called()

    def test_app_refusal_is_fenced_and_posts_a_single_notice(self):
        _, captain = self.started_captain()
        with self.later(), mock.patch.object(self, "api", wraps=self.app_status(stale=True)) as api:
            self.assertNotIn("reopen_candidate", self.keep(app_refused=[captain["id"], "old-wake"]))
            self.assertFalse(self.flags)
            heartbeat = captain["heartbeat_at"]
            self.assertEqual(self.keep(app_refused=[captain["id"], heartbeat])["status"], "owner_action")
            self.assertEqual(self.keep(app_refused=[captain["id"], heartbeat])["status"], "owner_action")
            self.assertNotIn("wake_candidate", self.keep())
        writes = [call for call in api.call_args_list if call.kwargs.get("method") == "PUT"]
        self.assertEqual(len(writes), 1)
        self.assertIn(self.app_session, self.flags[captain["id"]]["recovery"])
        self.popen.assert_not_called()

    def test_app_keeper_reports_refusal_through_cli_without_github_readiness(self):
        _, captain = self.started_captain()
        parser = shift_cli.ArgumentParser()
        shift_cli.configure_shift_parser(parser)
        args = parser.parse_args(["--config", str(self.path), "claude-captain", "--keeper",
                                  "--app-recovery-refused", captain["id"], captain["heartbeat_at"]])
        with self.later(), mock.patch.object(self, "api", self.app_status(stale=True)), \
                mock.patch.object(shift_cli.claude_readiness, "readiness",
                                  return_value={"blocker": "gh signed out"}):
            result = shift_cli._claude_captain_command(self.api, self.config, args, {}, self.charter)
        self.assertEqual(result["captain"]["status"], "owner_action")
        self.popen.assert_not_called()

    def test_app_keeper_never_offers_recovery_for_a_different_app_binding(self):
        _, captain = self.started_captain()
        self.config["claude_code_app_captain"]["session_id"] = "aeeaada9-af8f-4999-98dc-51a02ea6d89b"
        with self.later(), mock.patch.object(self, "api", self.app_status(stale=True)):
            self.assertNotIn("wake_candidate", self.keep())
            self.assertNotIn("app_session", self.keep())
            self.crash()
            self.assertNotIn("reopen_candidate", self.keep())
        self.assertNotIn(self.app_session, self.flags[captain["id"]]["recovery"])

    def test_app_keeper_leaves_stop_outage_and_pending_launch_alone(self):
        _, captain = self.started_captain()
        self.config["claude_code_launch"] = "app"
        self.crash()
        with self.later(), mock.patch.object(self, "api", self.app_status(stale=True, stop=True)):
            self.assertNotIn("reopen_candidate", self.keep(charter_revision=self.charter["revision"]))
        with mock.patch.object(self, "api", side_effect=APIError("unavailable")), self.assertRaises(APIError):
            self.keep()
        path = claude_captain._record_path(self.path)
        path.write_text(json.dumps({"session_id": "aeeaada9-af8f-4999-98dc-51a02ea6d89b", "parent": captain["id"],
                                    "app": True, "cwd": str(self.cwd)}), encoding="utf-8")
        with self.later(), mock.patch.object(self, "api", self.app_status(stale=True)):
            self.assertEqual(self.keep()["status"], "pending")
        self.assertFalse(any(flag["notify_owner"] for flag in self.api("/v1/flags")["flags"]))
        self.popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
