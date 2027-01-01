"""Claude Code adapter contract: shared stage/recovery suites plus the adapter's own paths."""

from argparse import Namespace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from phalanx import claude_code, shift, shift_cli, tool_path, usage_collection
from phalanx.charter import ShiftError, load_config
from phalanx.session_links import session_reference

from shift_fixtures import ShiftFixture
import test_shift
import test_writer_delivery
import test_writers

RUNTIME = "claude-code"
CAPTAIN = "claude-code://sessions/0123abcd-0123-4567-89ab-0123456789ab"


# The shared writer stage, delivery and recovery suites, rerun under the Claude Code adapter.
class ClaudeCodeWriterTest(test_writers.WriterTest):
    RUNTIME, CAPTAIN_SESSION = RUNTIME, CAPTAIN


class ClaudeCodeWriterCapacityTest(test_writers.WriterCapacityTest):
    RUNTIME, CAPTAIN_SESSION = RUNTIME, CAPTAIN


class ClaudeCodeWriterDeliveryTest(test_writer_delivery.WriterDeliveryTest):
    RUNTIME, CAPTAIN_SESSION = RUNTIME, CAPTAIN


class ClaudeCodeWriterDeliverySteeringTest(test_writer_delivery.WriterDeliverySteeringTest):
    RUNTIME, CAPTAIN_SESSION = RUNTIME, CAPTAIN


class ClaudeCodeShiftTest(test_shift.ShiftTest):
    RUNTIME = RUNTIME


def stamp(moment):
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def write_transcript(path, session_id, cwd, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"sessionId": session_id, "cwd": str(cwd), "version": "2.0.0", **record})
             for record in records]
    path.write_text("\n".join(lines) + "\n{partial", encoding="utf-8")


def kickoff_records(nonce, start, *, tokens=(10, 4), step=timedelta(seconds=1)):
    return [
        {"type": "user", "timestamp": stamp(start), "message": {"role": "user", "content": claude_code.prompt(nonce)}},
        # Streaming writes one line per content block; usage is counted once per message.
        *({"type": "assistant", "timestamp": stamp(start + step), "requestId": "req-1",
           "message": {"id": "msg-1", "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1],
                                                "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2}}}
          for _ in range(2)),
        {"type": "system", "subtype": "compact_boundary", "timestamp": stamp(start + 2 * step)},
    ]


class ClaudeCodeAdapterTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)

    def test_project_folder_and_session_identity(self):
        self.assertEqual(claude_code.project_dir(r"C:\Users\me\repo.x", self.home).name, "C--Users-me-repo-x")
        self.assertEqual(claude_code.project_dir("/home/me/repo", self.home).name, "-home-me-repo")
        self.assertEqual(claude_code.session_id_for("nonce-1"), claude_code.session_id_for("nonce-1"))
        self.assertNotEqual(claude_code.session_id_for("nonce-1"), claude_code.session_id_for("nonce-2"))
        self.assertEqual(session_reference(claude_code.session_id_for("n"), RUNTIME),
                         "claude-code://sessions/" + claude_code.session_id_for("n"))

    def test_transcript_kickoff_compactions_and_windowed_usage(self):
        start = datetime.now(UTC) - timedelta(minutes=5)
        path = self.home / "s.jsonl"
        write_transcript(path, "s", self.home, [
            *kickoff_records("nonce-1", start),
            {"type": "assistant", "isSidechain": True, "timestamp": stamp(start + timedelta(seconds=3)),
             "message": {"id": "msg-2", "usage": {"input_tokens": 5, "output_tokens": 1}}},
            {"type": "assistant", "timestamp": stamp(start + timedelta(hours=1)),
             "message": {"id": "late", "usage": {"input_tokens": 99, "output_tokens": 99}}},
        ])
        session = claude_code.read_session(path, self.home)
        self.assertIn("nonce-1", session["first_message"])
        self.assertEqual(session["compaction_count"], 1)
        tokens, messages = claude_code.usage(session, start, start + timedelta(minutes=1))
        self.assertEqual(messages, 2)
        self.assertEqual(tokens, {"input": 15, "output": 5})
        tokens, _ = claude_code.usage(session, start, start + timedelta(seconds=2))
        self.assertEqual(tokens, {"input": 10, "output": 4, "cache_read": 3, "cache_write": 2})
        with self.assertRaisesRegex(ShiftError, "ran outside"):
            claude_code.read_session(path, self.home / "elsewhere")
        self.assertIsNone(claude_code.read_session(self.home / "missing.jsonl"))

    def test_writer_launch_recovers_by_derived_session_and_refuses_foreign_kickoffs(self):
        worktree = self.home / "worktree"
        worktree.mkdir()
        launch = {"worktree": str(worktree), "kickoff": "Writer nonce: nonce-1",
                  "session_identity": {"writer_nonce": "nonce-1"}}
        plan = claude_code.writer_launch(launch, command=["claude", "--permission-mode", "acceptEdits"],
                                         home=self.home)
        session_id = claude_code.session_id_for("nonce-1")
        self.assertIsNone(plan["session"])
        self.assertEqual(plan["argv"], ["claude", "--permission-mode", "acceptEdits", "--session-id", session_id,
                                        claude_code.prompt("nonce-1")])
        path = claude_code.transcript_path(worktree.resolve(), session_id, self.home)
        write_transcript(path, session_id, worktree.resolve(), kickoff_records("other", datetime.now(UTC)))
        with self.assertRaisesRegex(ShiftError, "does not carry this writer nonce"):
            claude_code.writer_launch(launch, home=self.home)
        write_transcript(path, session_id, worktree.resolve(), kickoff_records("nonce-1", datetime.now(UTC)))
        self.assertEqual(claude_code.writer_launch(launch, home=self.home)["session"]["session_id"], session_id)
        later = [{**record, "cwd": str(worktree.resolve() / "server")} for record in
                 kickoff_records("nonce-1", datetime.now(UTC))[1:]]
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()[:-1]]
        path.write_text("\n".join(json.dumps(record) for record in [*records, *later]) + "\n", encoding="utf-8")
        self.assertEqual(claude_code.writer_launch(launch, home=self.home)["session"]["session_id"], session_id)
        foreign = claude_code.transcript_path(worktree.resolve(), "foreign", self.home)
        write_transcript(foreign, "foreign", self.home, kickoff_records("x", datetime.now(UTC)))
        rejected, = [entry for entry in claude_code.inventory([worktree], self.home) if entry["id"] == "foreign"]
        self.assertIn("ran outside", rejected["error"])
        foreign.unlink()
        listed, = claude_code.inventory([worktree], self.home)
        self.assertEqual((listed["id"], listed["writer_nonce"], listed["compaction_count"]), (session_id, "nonce-1", 2))
        for prompt_text in (claude_code.prompt("x"),):
            self.assertNotRegex(prompt_text, r"[\"'\n\\]")

    def test_terminal_launch_is_operator_configured(self):
        self.assertFalse(claude_code.start(["claude"], self.home, None))
        with mock.patch.object(claude_code, "subprocess") as process:
            self.assertTrue(claude_code.start([sys.executable, "x"], self.home, [sys.executable, "-d", ""]))
        self.assertEqual(process.Popen.call_args.args[0], [sys.executable, "-d", "", sys.executable, "x"])
        self.assertEqual(process.Popen.call_args.kwargs["cwd"], self.home)

    def load_launcher(self, **settings):
        path = self.home / "shift.json"
        path.write_text(json.dumps({
            "base_url": "http://127.0.0.1:1", "repositories": {}, "charter": "charter.toml",
            "worktrees": str(self.home), "runtime": RUNTIME, **settings}), encoding="utf-8")
        return load_config(path)

    def documented_terminals(self):
        docs = Path(__file__).resolve().parents[1] / "docs"
        for name in ("claude-code.md", "pilots/claude-code-audit.md"):
            example, = re.findall(r'`(\["cmd".*?\])`', (docs / name).read_text(encoding="utf-8"))
            yield json.loads(example)

    def test_documented_terminal_examples_load(self):
        for example in self.documented_terminals():
            self.assertEqual(self.load_launcher(claude_code_terminal=example)["claude_code_terminal"], example)

    def test_invalid_launcher_settings_name_the_key_and_a_working_example(self):
        for key in ("codex_app_server", "claude_code", "claude_code_terminal"):
            for invalid in ("cmd /c start", [], [""], [" "], ["cmd", 1], None):
                with self.subTest(key=key, invalid=invalid), self.assertRaises(ShiftError) as caught:
                    self.load_launcher(**{key: invalid})
                self.assertIn(f"Shift config {key} ", str(caught.exception))
                example = json.loads(str(caught.exception).partition("for example ")[2])
                self.assertEqual(self.load_launcher(**{key: example})[key], example)

    def test_writer_environment_drops_session_markers_and_adds_installed_tools(self):
        inherited, installed = str(self.home / "old"), str(self.home / "new")
        environment = {"PATH": inherited, "CLAUDE_CONFIG_DIR": "kept", "CLAUDECODE": "1",
                       "CLAUDE_CODE_SESSION_ID": "captain", "CLAUDE_CODE_MESSAGING_TOKEN": "captain"}
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(tool_path, "_installed_path",
                                return_value=[inherited + os.sep, "", installed, installed])):
            self.assertEqual(claude_code.writer_environment(), {
                "PATH": os.pathsep.join([inherited, installed]), "CLAUDE_CONFIG_DIR": "kept"})
        if os.name == "nt":
            self.assertTrue(tool_path._installed_path())
        else:
            self.assertEqual(tool_path._installed_path(), [])

    def start_probe(self, terminal):
        """Start a Python probe, never Claude Code, and return what reached it."""
        worktree = self.home / "item worktree"
        worktree.mkdir()
        probe, output = self.home / "probe script.py", self.home / "probe.json"
        probe.write_text(
            "import json, os, sys\n"
            "partial = sys.argv[1] + '.partial'\n"
            "with open(partial, 'w', encoding='utf-8') as file:\n"
            "    json.dump([sys.argv[2:], os.getcwd(), 'CLAUDECODE' in os.environ], file)\n"
            "os.replace(partial, sys.argv[1])\n", encoding="utf-8")
        arguments = ["--session-id", "id", "", claude_code.prompt("nonce-1")]
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertTrue(claude_code.start(
                [sys.executable, str(probe), str(output), *arguments], worktree, terminal))
        deadline = time.monotonic() + 30
        while not output.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        received, cwd, marked = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(received, arguments)
        self.assertTrue(os.path.samefile(cwd, worktree))
        self.assertFalse(marked)
        # Windows keeps the directory in use until the launcher and probe have exited.
        while True:
            try:
                shutil.rmtree(worktree)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    @unittest.skipUnless(os.name == "nt", "cmd start exists only on Windows")
    def test_documented_windows_terminal_keeps_arguments_and_directory(self):
        self.start_probe(next(self.documented_terminals()))

    @unittest.skipIf(os.name == "nt", "env is a POSIX launcher")
    def test_posix_launcher_keeps_arguments_and_directory(self):
        self.start_probe(["env"])

    def test_launcher_installed_after_the_captain_is_started_by_its_path(self):
        installed = self.home / "new"
        installed.mkdir()
        launcher = Path(shutil.copy(sys.executable, installed / ("term.exe" if os.name == "nt" else "term")))
        with (mock.patch.object(tool_path, "_installed_path", return_value=[str(installed)]),
              mock.patch.object(claude_code.subprocess, "Popen") as popen):
            claude_code.start([sys.executable], self.home, ["term"])
        self.assertTrue(os.path.samefile(popen.call_args.args[0][0], launcher))

    def test_failed_starts_name_the_setting(self):
        missing = str(self.home / "missing")
        for argv, terminal, key in (([sys.executable], [missing], "claude_code_terminal"),
                                    ([missing], [sys.executable], "claude_code")):
            with (self.subTest(key=key), mock.patch.object(claude_code.subprocess, "Popen") as popen,
                  self.assertRaisesRegex(ShiftError, f"{key} executable .* not found")):
                claude_code.start(argv, self.home, terminal)
            popen.assert_not_called()
        with (mock.patch.object(claude_code.subprocess, "Popen", side_effect=PermissionError("denied")),
              self.assertRaisesRegex(ShiftError, "Cannot start the Claude Code terminal launcher: denied")):
            claude_code.start([sys.executable], self.home, [sys.executable])


class ClaudeCodeCaptainTest(ShiftFixture, unittest.TestCase):
    RUNTIME = RUNTIME

    def setUp(self):
        super().setUp()
        # Claude Code workers open by worktree path, so no shared native workspace is needed.
        self.config.pop("session_workspace")
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_captain_launches_confirms_inventories_and_measures_a_writer(self):
        native = "0123ABCD-0123-4567-89AB-0123456789AB"
        captain = shift.start(self.api, self.charter, native, runtime=RUNTIME, config=self.config)["captain"]
        self.assertEqual(captain["session_ref"], "claude-code://sessions/" + native)
        current = self.api("/v1/captains/current?session_ref=" + "claude-code://sessions/" + native.lower())
        self.assertEqual(current["captain"]["id"], captain["id"])

        item = self.item()
        launch = shift.launch(self.api, self.config, self.charter, captain["id"], item["id"])
        self.assertEqual(launch["writer"]["runtime"], RUNTIME)
        launch_file = self.home / "launch.json"
        launch_file.write_text(json.dumps(launch), encoding="utf-8")
        args = Namespace(captain=captain["id"], launch=launch_file, restart=False)
        nonce = launch["session_identity"]["writer_nonce"]
        session_id = claude_code.session_id_for(nonce)

        with mock.patch.object(claude_code, "subprocess") as process:
            popen = process.Popen
            first = shift_cli._claude_writer_command(self.api, self.config, args)
            self.assertEqual((first["status"], first["session_id"]), ("not_started", session_id))
            popen.assert_not_called()
            self.assertEqual(claude_code.kickoff_path(launch["worktree"]).read_text(encoding="utf-8"),
                             launch["kickoff"])
            # A staged start is never repeated blindly; --restart is the explicit recovery.
            self.assertEqual(shift_cli._claude_writer_command(self.api, self.config, args)["status"], "pending")
            restart = Namespace(**{**vars(args), "restart": True})
            config = dict(self.config, claude_code=[sys.executable], claude_code_terminal=["missing-terminal"])
            with self.assertRaisesRegex(ShiftError, "claude_code_terminal executable"):
                shift_cli._claude_writer_command(self.api, config, restart)
            popen.assert_not_called()
            # A start that never happened is not left pending.
            config["claude_code_terminal"] = [sys.executable, ""]
            self.assertEqual(shift_cli._claude_writer_command(self.api, config, args)["status"], "starting")
            self.assertEqual(popen.call_args.args[0][:3], [sys.executable, "", sys.executable])
            self.assertEqual(shift_cli._claude_writer_command(self.api, config, args)["status"], "pending")
            self.assertEqual(shift_cli._claude_writer_command(self.api, config, restart)["status"], "starting")

        worktree = Path(launch["worktree"]).resolve()
        # Events fall inside writer ownership and before the provisional cutoff.
        start = datetime.fromisoformat(launch["writer"]["created_at"]) + timedelta(milliseconds=1)
        write_transcript(claude_code.transcript_path(worktree, session_id), session_id, worktree,
                         kickoff_records(nonce, start, step=timedelta(milliseconds=1)))
        time.sleep(0.01)
        confirmed = shift_cli._claude_writer_command(self.api, self.config, args)
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertEqual(confirmed["writer"]["session_id"], session_id)
        listed, = claude_code.inventory([worktree])
        self.assertEqual(listed["writer_nonce"], nonce)

        token = json.loads(shift.credential_path(worktree).read_text(encoding="utf-8"))["token"]
        writer_api = lambda route, body=None: self.ok(route, token, body)
        provisional = usage_collection.active_snapshot(writer_api)
        self.assertEqual((provisional["status"], provisional["provider"]), ("pending_final", "anthropic"))
        self.assertEqual(provisional["tokens"]["input"], 10)
        self.ok("/v1/writer/usage", token, provisional)

        for field in ({"report_markdown": "# Report\n"}, {"report_revision": None}, {"report_revision": None}):
            binding = self.ok("/v1/writer", token)
            if "report_revision" in field:
                field = {"report_revision": binding["state"]["report_draft"]}
            self.ok(f"/v1/items/{item['id']}/executions/{binding['id']}/result", token, {
                "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
                "expected_version": binding["version"], "outcome": "succeeded", **field})
        pending, = self.api(f"/v1/captains/{captain['id']}")["usage_backfill"]
        self.assertEqual(pending["session_id"], session_id)
        final = Namespace(file=None, item=item["id"], execution=pending["execution_id"], writer=pending["writer_id"],
                          captain=captain["id"], native=None, unavailable=None)
        self.assertTrue(shift_cli._usage_command(self.api, final, self.config)["accepted"])
        self.assertEqual(self.api(f"/v1/captains/{captain['id']}")["usage_backfill"], [])

    def ok(self, route, token, body=None):
        status, response = self.request(route, token, body)
        self.assertEqual(status, 200, response)
        return response


if __name__ == "__main__":
    unittest.main()
