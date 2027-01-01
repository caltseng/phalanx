"""`shift claude-captain`: config setup, one visible session, exact resume and owner-only trust."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from phalanx import claude_captain, claude_code, shift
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

    def open(self, **options):
        return claude_captain.open_captain(self.api, self.config, self.path, "phx-command",
                                           **{"cwd": self.cwd, **options})

    def launched(self):
        """Return the client arguments and directory of the only terminal opened since the last call."""
        call, = self.popen.call_args_list
        self.popen.reset_mock()
        return call.args[0][2:], call.kwargs["cwd"]

    def transcript(self, session_id, *, at=None, cwd=None):
        path = claude_code.transcript_path(cwd or self.cwd, session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "sessionId": session_id, "cwd": str(cwd or self.cwd), "type": "user",
            "timestamp": (at or datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
            "message": {"content": "kickoff"}}) + "\n", encoding="utf-8")

    def register(self, session_id, **options):
        return shift.start(self.api, self.charter, session_id, runtime="claude-code", **options)["captain"]

    def test_first_start_is_visible_has_no_parent_and_is_never_repeated(self):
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
        self.assertNotRegex(arguments[3], r"[\"'\n\\]")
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
        with mock.patch.object(claude_captain, "_running", return_value=True):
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

    def hand_off(self, captain):
        shift.handoff(self.api, self.charter, captain["id"], "note", "phx-command")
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

    def test_open_client_is_recognized_by_session_and_process(self):
        folder = self.home / "sessions"
        folder.mkdir()
        (folder / "1.json").write_text("{partial", encoding="utf-8")
        (folder / "2.json").write_text(json.dumps({"sessionId": OTHER, "pid": 4242}), encoding="utf-8")
        for output, running in (('"claude.exe","4242"', True), ("INFO: No tasks are running", False)):
            with mock.patch.object(claude_captain.subprocess, "run", return_value=mock.Mock(stdout=output)):
                self.assertEqual(claude_captain._running(OTHER), running)
        with mock.patch.object(claude_captain.subprocess, "run", side_effect=OSError):
            self.assertTrue(claude_captain._running(OTHER))
            self.assertFalse(claude_captain._running("another"))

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


if __name__ == "__main__":
    unittest.main()
