"""Claude Code adapter contract: shared stage/recovery suites plus the adapter's own paths."""

from argparse import Namespace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from phalanx import claude_close, claude_code, shift, shift_cli, tool_path, usage_collection
from phalanx.charter import ShiftError, load_config
from phalanx.flag_actions import required_flag_actions
from phalanx.session_links import session_reference

from shift_fixtures import ShiftFixture
import test_shift
import test_writer_delivery
import test_writers

RUNTIME = "claude-code"
CAPTAIN = "claude-code://sessions/0123abcd-0123-4567-89ab-0123456789ab"
# Synthetic app session: its transcript ID and the app's own local ID differ.
APP_TRANSCRIPT = "44ef2d3c-0000-4000-8000-000000000001"
APP_LOCAL = "local_9cb3eae0-0000-4000-8000-000000000002"
APP_LINK = f"claude://claude.ai/epitaxy/{APP_LOCAL}"


def writer_args(captain, launch, **options):
    return Namespace(**{"captain": captain, "launch": launch, "restart": False, "refused": None,
                        "app_session": None, "app_link": None, **options})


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


def app_message(nonce):
    # The app puts the background first and adds its own notes after the task.
    return (f"Background (from the session that started this one):\n{claude_code.APP_BACKGROUND}\n\n"
            f"Task:\n{claude_code.prompt(nonce)}\n\nShared notes folder for this group of sessions: notes")


def kickoff_records(nonce, start, *, tokens=(10, 4), step=timedelta(seconds=1), message=None):
    return [
        {"type": "user", "timestamp": stamp(start),
         "message": {"role": "user", "content": message or claude_code.prompt(nonce)}},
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
        usage = claude_code.usage(session, start, start + timedelta(minutes=1))
        self.assertEqual(usage["messages"], 2)
        self.assertEqual(usage["tokens"], {"input": 15, "output": 5})
        usage = claude_code.usage(session, start, start + timedelta(seconds=2))
        self.assertEqual(usage["tokens"], {"input": 10, "output": 4, "cache_read": 3, "cache_write": 2, "total": 19})
        with self.assertRaisesRegex(ShiftError, "ran outside"):
            claude_code.read_session(path, self.home / "elsewhere")
        self.assertIsNone(claude_code.read_session(self.home / "missing.jsonl"))

    def test_usage_covers_models_subagents_reasoning_and_missing_transcripts(self):
        start = datetime.now(UTC) - timedelta(minutes=5)

        def message(key, model, output=10, offset=1, **usage):
            return {"type": "assistant", "timestamp": stamp(start + timedelta(seconds=offset)),
                    "message": {"id": key, "model": model, "content": [{"type": "text", "text": "private words"}],
                                "usage": {"input_tokens": 2, "output_tokens": output, "cache_read_input_tokens": 100,
                                          "cache_creation_input_tokens": 30, "speed": "standard",
                                          "output_tokens_details": {"thinking_tokens": 4},
                                          "cache_creation": {"ephemeral_5m_input_tokens": 10,
                                                             "ephemeral_1h_input_tokens": 20}, **usage}}}

        def launched(agent, offset=1):
            return {"type": "user", "timestamp": stamp(start + timedelta(seconds=offset)), "isMeta": True,
                    "toolUseResult": {"agentId": agent}}

        path = self.home / "s.jsonl"
        folder = self.home / "s" / "subagents"
        write_transcript(path, "s", self.home, [
            message("m1", "model-a", 1), message("m1", "model-a"), message("m2", "model-b"),
            message("m3", "model-b", cache_read_input_tokens=100_000), message("m4", "model-b", speed="fast"),
            message("notice", "<synthetic>"), launched("one"), launched("late", 7200)])
        # The subagent repeats one inherited message, and one of its messages is outside ownership.
        write_transcript(folder / "agent-one.jsonl", "s", self.home, [
            message("m1", "model-a"), message("s1", "model-b"), message("s2", "model-b", offset=7200)])

        def collect():
            return claude_code.usage(claude_code.read_session(path), start, start + timedelta(minutes=1))

        usage = collect()
        self.assertEqual(usage["messages"], 5)
        self.assertEqual(usage["tokens"], {"input": 10, "output": 50, "cache_read": 100_400, "cache_write": 150,
                                           "reasoning": 20, "total": 100_610})
        self.assertEqual(usage["subagents"], {"included": 1, "missing": 0})
        self.assertEqual([(row["agent"], row["model"], row["pricing"], row["messages"]) for row in usage["model_usage"]],
                         [("main", "model-a", "standard", 1), ("main", "model-b", "other", 1),
                          ("main", "model-b", "over_100k", 1), ("main", "model-b", "standard", 1),
                          ("subagent", "model-b", "standard", 1)])
        self.assertEqual({row["cache_write_1h"] for row in usage["model_usage"]}, {20})
        for field, value in usage["tokens"].items():
            self.assertEqual(sum(row["tokens"][field] for row in usage["model_usage"]), value)
        self.assertNotIn("private", json.dumps(usage))

        # A launched, described or empty subagent transcript that cannot be read makes coverage partial.
        write_transcript(path, "s", self.home, [message("m1", "model-a", output_tokens_details=None,
                                                         cache_creation=None), launched("gone")])
        (folder / "agent-described.meta.json").write_text("{}", encoding="utf-8")
        (folder / "agent-empty.jsonl").write_text("not json", encoding="utf-8")
        usage = collect()
        self.assertEqual(usage["subagents"], {"included": 1, "missing": 3})
        self.assertNotIn("reasoning", usage["tokens"])
        self.assertEqual(usage["tokens"]["total"], 284)
        self.assertNotIn("cache_write_1h", usage["model_usage"][0])

    def test_writer_launch_recovers_by_derived_session_and_refuses_foreign_kickoffs(self):
        worktree = self.home / "worktree"
        worktree.mkdir()
        launch = {"worktree": str(worktree), "kickoff": "Writer nonce: nonce-1",
                  "session_identity": {"writer_nonce": "nonce-1"}}
        plan = claude_code.writer_launch(launch, command=["claude", "--permission-mode", "acceptEdits"],
                                         home=self.home)
        session_id = claude_code.session_id_for("nonce-1")
        self.assertIsNone(plan["session"])
        self.assertEqual(plan["argv"], ["claude", "--permission-mode", "acceptEdits", "--no-chrome",
                                        "--session-id", session_id,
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

    def test_writers_decline_browser_tools_unless_the_owner_chose(self):
        launch = {"worktree": str(self.home), "kickoff": "Writer nonce: nonce-1",
                  "session_identity": {"writer_nonce": "nonce-1"}}
        for mode in ("terminal", "app-or-terminal", "background"):
            for command, expected in ((None, ["claude", "--no-chrome"]), (["claude", "--chrome"], ["claude", "--chrome"]),
                                      (["claude", "--no-chrome"], ["claude", "--no-chrome"])):
                with self.subTest(mode=mode, command=command):
                    argv = claude_code.writer_launch(launch, command=command, mode=mode, home=self.home)["argv"]
                    self.assertEqual(argv[:2], expected)
                    self.assertEqual(sum("chrome" in part for part in argv), 1)

    def test_client_process_is_the_client_and_not_its_launcher(self):
        session = claude_code.session_id_for("nonce-1")
        command = f"claude --no-chrome --session-id {session} prompt"
        for rows, expected in (
                ({5: (1, "claude --session-id other")}, None),
                ({5: (1, command)}, 5),
                ({5: (1, f"xterm -e {command}"), 9: (5, command)}, 9),
                # These windows can stay open after the client has exited.
                ({5: (1, f'"C:\\Windows\\system32\\cmd.exe" /K {command}')}, None),
                ({5: (1, f"cmd /c start {command}")}, None),
                ({5: (1, f'"C:\\Program Files\\WindowsApps\\T\\WindowsTerminal.exe" {command}')}, None),
                ({5: (1, f'"C:\\Tools\\claude.exe" --session-id {session} C:\\cmd x')}, 5)):
            with self.subTest(rows=rows), mock.patch.object(claude_close, "processes", return_value=rows):
                self.assertEqual(claude_close.client_process(session), expected)

    def test_client_process_finds_a_real_process_on_this_host(self):
        session = claude_code.session_id_for("real")
        self.assertIsNone(claude_close.client_process(session))
        client = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()", "--session-id", session], stdin=subprocess.PIPE)
        try:
            self.assertIsNotNone(claude_close.client_process(session))
        finally:
            client.communicate()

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

    def test_launch_mode_is_owner_selected_and_validated(self):
        self.assertNotIn("claude_code_launch", self.load_launcher())
        self.assertEqual(self.load_launcher(claude_code_launch="app")["claude_code_launch"], "app")
        for invalid in ("desktop", None, True, ["app"]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ShiftError, "claude_code_launch must be one of"):
                self.load_launcher(claude_code_launch=invalid)
        with self.assertRaisesRegex(ShiftError, "needs claude_code_terminal"):
            self.load_launcher(claude_code_launch="app-or-terminal")
        self.load_launcher(claude_code_launch="app-or-terminal", claude_code_terminal=["term"])
        self.load_launcher(claude_code_launch="background")  # Needs no terminal.

    def test_app_values_must_match_each_other(self):
        self.assertIsNone(claude_code.app_link(None, None))
        self.assertIsNone(claude_code.app_link(APP_LOCAL, None))
        self.assertEqual(claude_code.app_link(APP_LOCAL, APP_LINK), APP_LINK)
        for session, link in ((None, APP_LINK), (APP_TRANSCRIPT, None), (APP_LOCAL, APP_LINK[:-1] + "3"),
                              (APP_LOCAL, f"https://claude.ai/epitaxy/{APP_LOCAL}"), (APP_LOCAL, "")):
            with self.subTest(session=session, link=link), self.assertRaises(ShiftError):
                claude_code.app_link(session, link)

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
                       "CLAUDE_CODE_SESSION_ID": "captain", "CLAUDE_CODE_HOST_SESSION_ID": "local_captain", "CLAUDE_CODE_MESSAGING_TOKEN": "captain"}
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(tool_path, "_temporary_roots", return_value=set()),
              mock.patch.object(tool_path, "_installed_path",
                                return_value=[inherited + os.sep, "", installed, installed])):
            self.assertEqual(claude_code.writer_environment(), {
                "PATH": os.pathsep.join([inherited, installed]), "CLAUDE_CONFIG_DIR": "kept",
                **({"NODEFAULTCURRENTDIRECTORYINEXEPATH": "1"} if os.name == "nt" else {})})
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
              mock.patch.object(tool_path, "_temporary_roots", return_value=set()),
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
        args = writer_args(captain["id"], launch_file)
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
        # A launched subagent without a transcript makes coverage partial but keeps the writer collectable.
        described = claude_code.transcript_path(worktree, session_id).with_suffix("") / "subagents"
        described.mkdir(parents=True)
        (described / "agent-gone.meta.json").write_text("{}", encoding="utf-8")
        partial = usage_collection.active_snapshot(writer_api)
        self.assertEqual(partial["status"], "partial")
        self.assertIn("1 subagent transcript(s) are missing", partial["reason"])
        self.ok("/v1/writer/usage", token, partial)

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

    def reserve(self, mode, **settings):
        """Register a Captain, reserve one writer and return a runner for `shift claude-writer`."""
        config = {**self.config, "claude_code_launch": mode, **settings}
        captain = shift.start(self.api, self.charter, CAPTAIN, runtime=RUNTIME, config=config)["captain"]
        item = self.item()
        launch = shift.launch(self.api, config, self.charter, captain["id"], item["id"])
        path = self.home / "launch.json"
        path.write_text(json.dumps(launch), encoding="utf-8")

        def run(**options):
            return shift_cli._claude_writer_command(self.api, {**config, **options.pop("config", {})},
                                                    writer_args(captain["id"], path, **options))
        return config, captain, item, launch, run

    def record(self, launch, session_id, **options):
        worktree = Path(launch["worktree"]).resolve()
        nonce = launch["session_identity"]["writer_nonce"]
        write_transcript(claude_code.transcript_path(worktree, session_id), session_id, worktree,
                         kickoff_records(nonce, datetime.now(UTC), **options))

    def test_app_writer_starts_once_and_is_confirmed_by_nonce_with_both_ids(self):
        _, _, _, launch, run = self.reserve("app")
        nonce = launch["session_identity"]["writer_nonce"]
        worktree = str(Path(launch["worktree"]).resolve())
        first = run()
        self.assertEqual(first["status"], "not_started")
        arguments = first["start_session"]
        self.assertEqual({key: arguments[key] for key in ("initiation", "context", "cwd", "use_worktree")},
                         {"initiation": "user_asked", "context": "fresh", "cwd": worktree, "use_worktree": False})
        self.assertEqual(claude_code.NONCE.findall(arguments["prompt"]), [nonce])
        self.assertLess(len(arguments["title"]), 60)
        self.assertGreaterEqual(len(arguments["background"]), 80)
        self.assertNotIn(nonce, arguments["background"])
        self.assertEqual(claude_code.kickoff_path(worktree).read_text(encoding="utf-8"), launch["kickoff"])
        # A lost reply or restarted Captain gets a reason to inspect, never a second set of arguments.
        pending = run()
        self.assertEqual(pending["status"], "pending")
        self.assertIn("list_sessions", pending["reason"])
        self.assertNotIn("start_session", pending)
        self.assertEqual(run(restart=True)["start_session"], arguments)

        # Other sessions at the worktree are not this writer.
        self.record(launch, "44ef2d3c-0000-4000-8000-00000000000f", message=app_message(nonce + "x"))
        self.assertEqual(run()["status"], "pending")
        self.record(launch, APP_TRANSCRIPT, message=app_message(nonce))
        confirmed = run()
        self.assertEqual((confirmed["status"], confirmed["session_id"]), ("confirmed", APP_TRANSCRIPT))
        linked = run(app_session=APP_LOCAL, app_link=APP_LINK)
        self.assertEqual(linked["app_session_id"], APP_LOCAL)
        self.assertEqual((linked["writer"]["session_id"], linked["writer"]["session_url"]), (APP_TRANSCRIPT, APP_LINK))
        # A replay without the app values keeps them, and a later mode change finds the same session.
        self.assertEqual(run(config={"claude_code_launch": "terminal"})["writer"]["session_url"], APP_LINK)
        entry = next(entry for entry in claude_code.inventory([worktree]) if entry["id"] == APP_TRANSCRIPT)
        self.assertEqual(entry["writer_nonce"], nonce)
        observed = self.api(f"/v1/operator/items/{launch['item_id']}")["item"]["writer"]["session_link"]
        self.assertEqual(observed["url"], APP_LINK)

    def test_replayed_launch_with_another_kickoff_never_starts_twice(self):
        for mode, settings in (("app", {}), ("app-or-terminal", {
                "claude_code": [sys.executable], "claude_code_terminal": [sys.executable]})):
            with self.subTest(mode=mode), mock.patch.object(claude_code, "subprocess") as process:
                _, _, _, launch, run = self.reserve(mode, **settings)
                self.assertEqual(run(app_session=APP_LOCAL)["status"], "pending")
                self.assertEqual(run()["status"], "not_started")
                path = self.home / "launch.json"
                # Same nonce, other text: a new charter revision, or a goal with Windows line endings.
                launch["kickoff"] += "\r\nAnother charter revision\r\n"
                path.write_text(json.dumps(launch), encoding="utf-8")
                self.assertEqual(run()["status"], "pending")
                self.assertEqual(run(restart=True)["status"], "not_started")
                self.assertEqual(run()["status"], "pending")
                self.assertEqual(run(refused="refused")["status"], "waiting" if mode == "app" else "starting")
                if mode == "app":
                    continue
                launch["kickoff"] += "changed again"
                path.write_text(json.dumps(launch), encoding="utf-8")
                for options in ({}, {"refused": "refused"}):
                    self.assertEqual(run(**options)["status"], "pending")
                process.Popen.assert_called_once()

    def test_unreadable_transcript_never_allows_a_start(self):
        _, _, _, launch, run = self.reserve("app")
        other = claude_code.transcript_path(Path(launch["worktree"]).resolve(), APP_TRANSCRIPT)
        other.mkdir(parents=True)
        with self.assertRaisesRegex(ShiftError, "Cannot read the Claude Code transcript"):
            run()

    def test_unrecorded_and_duplicate_app_sessions_stay_pending(self):
        _, _, _, launch, run = self.reserve("app")
        nonce = launch["session_identity"]["writer_nonce"]
        worktree = Path(launch["worktree"]).resolve()
        write_transcript(claude_code.transcript_path(worktree, APP_TRANSCRIPT), APP_TRANSCRIPT, worktree,
                         [{"type": "queue-operation", "operation": "enqueue", "content": app_message(nonce)}])
        for options in ({}, {"restart": True}, {"refused": "no"}):
            with self.subTest(options=options):
                starting = run(**options)
                self.assertEqual(starting["status"], "pending")
                self.assertIn("has not recorded", starting["reason"])
        self.record(launch, APP_TRANSCRIPT, message=app_message(nonce))
        self.record(launch, claude_code.session_id_for(nonce))
        duplicate = run()
        self.assertEqual(duplicate["status"], "pending")
        self.assertIn(APP_TRANSCRIPT, duplicate["reason"])
        self.assertIsNone(self.api(f"/v1/operator/items/{launch['item_id']}")["item"]["writer"]["session_id"])

    def test_refused_app_start_waits_and_can_start_on_an_owner_turn(self):
        config, captain, item, launch, run = self.reserve("app")
        run()
        with self.assertRaisesRegex(ShiftError, "exact refusal"):
            run(refused=" ")
        run(restart=True)
        with mock.patch.object(claude_code, "subprocess") as process:
            waiting = run(refused="this turn was started by an automated event")
            process.Popen.assert_not_called()
        self.assertEqual(waiting["status"], "waiting")
        self.assertFalse(claude_code.kickoff_path(launch["worktree"]).exists())
        observed = self.api(f"/v1/operator/items/{item['id']}")["item"]
        self.assertEqual(observed["pickup"]["code"], "held")
        self.assertIn("automated event", observed["pickup"]["reason"])
        self.assertEqual(shift.status(self.api, self.charter, captain["id"])["launch_deficit"], 0)
        self.api(f"/v1/items/{item['id']}/captain-actions", body={
            "captain_id": captain["id"], "action": "released", "reason": "The owner began this turn"})
        again = shift.launch(self.api, config, self.charter, captain["id"], item["id"])
        # Replaying the old refusal cannot hold the relaunched item.
        with self.assertRaisesRegex(ShiftError, "no requested app start"):
            run(refused="this turn was started by an automated event")
        self.assertEqual(again["worktree"], launch["worktree"])
        self.assertNotEqual(again["writer"]["id"], launch["writer"]["id"])

    def test_refused_app_start_uses_only_the_configured_terminal_fallback(self):
        _, _, _, launch, run = self.reserve("app-or-terminal", claude_code=[sys.executable],
                                            claude_code_terminal=[sys.executable, ""])
        session_id = claude_code.session_id_for(launch["session_identity"]["writer_nonce"])
        with mock.patch.object(claude_code, "subprocess") as process:
            popen = process.Popen
            self.assertEqual(run()["status"], "not_started")
            popen.assert_not_called()
            # A fallback that could not start stays retryable.
            with self.assertRaisesRegex(ShiftError, "not found"):
                run(refused="refused", config={"claude_code_terminal": ["missing-terminal"]})
            fallback = run(refused="refused")
            self.assertEqual((fallback["status"], fallback["session_id"]), ("starting", session_id))
            # A lost reply must not open a second terminal.
            for options in ({}, {"refused": "refused"}):
                self.assertEqual(run(**options)["status"], "pending")
            popen.assert_called_once()
            self.record(launch, session_id)
            # A late refusal report confirms the session that exists instead of starting another.
            self.assertEqual(run(refused="refused")["session_id"], session_id)
            popen.assert_called_once()
        with self.assertRaisesRegex(ShiftError, "runs in a terminal"):
            run(app_session=APP_LOCAL)

    def startup_flags(self):
        return [flag for flag in self.api("/v1/flags")["flags"] if flag["kind"] == "writer_startup_prompt"]

    def age_start(self, launch):
        staged = claude_code.kickoff_path(launch["worktree"])
        past = time.time() - shift_cli.STARTUP_SECONDS - 1
        os.utime(staged, (past, past))

    def test_writer_stuck_at_a_startup_question_is_named_and_reaches_the_owner_once(self):
        settings = {"claude_code": [sys.executable], "claude_code_terminal": [sys.executable]}
        for mode, begin in (("terminal", [{}]), ("app-or-terminal", [{}, {"refused": "refused"}])):
            with (self.subTest(mode=mode), mock.patch.object(claude_code, "subprocess") as process,
                  mock.patch.object(claude_close, "client_process", return_value=4321) as client):
                _, _, _, launch, run = self.reserve(mode, **settings)
                for options in begin:
                    run(**options)
                # A start that may only be slow is not reported.
                self.assertNotIn("window", run())
                client.assert_not_called()
                self.age_start(launch)
                stuck = run()
                self.assertEqual(stuck["status"], "pending")
                self.assertIn("probably waiting at a startup question", stuck["reason"])
                flag, = self.startup_flags()
                self.assertTrue(flag["notify_owner"])
                self.assertEqual(flag["execution_id"], launch["execution_id"])
                for part in (launch["session_name"], str(Path(launch["worktree"]).resolve()), "4321"):
                    self.assertIn(part, flag["recovery"])
                self.assertEqual(required_flag_actions([flag], [], "captain"), [])
                run()
                self.assertEqual(self.startup_flags(), [flag])
                # An unknown process state changes nothing that the owner was told.
                client.side_effect = ShiftError("no list")
                self.assertIn("could not be checked", run()["reason"])
                self.assertEqual(self.startup_flags(), [flag])
                client.side_effect, client.return_value = None, None
                self.assertIn("no process for its session is running", run()["reason"])
                self.assertEqual(self.startup_flags(), [])
                client.return_value = 4321
                run()
                self.assertEqual(len(self.startup_flags()), 1)
                process.Popen.assert_called_once()
                self.record(launch, claude_code.session_id_for(launch["session_identity"]["writer_nonce"]))
                self.assertEqual(run()["status"], "confirmed")
                self.assertEqual(self.startup_flags(), [])

    def test_modes_without_the_app_reject_app_options(self):
        for mode in ("terminal", "background"):
            _, _, _, _, run = self.reserve(mode)
            for options in ({"refused": "x"}, {"app_session": APP_LOCAL}):
                with self.subTest(mode=mode, options=options), self.assertRaisesRegex(ShiftError, "claude_code_launch"):
                    run(**options)

    def fake_client(self, body):
        """A client that logs its arguments and directory, then behaves as `body` says."""
        script = self.home / "client.py"
        script.write_text("import json, os, sys, time\n"
                          f"with open({str(self.home / 'starts.jsonl')!r}, 'a', encoding='utf-8') as log:\n"
                          "    log.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(),\n"
                          "                          'marked': 'CLAUDECODE' in os.environ}) + '\\n')\n"
                          f"{body}\n", encoding="utf-8")
        return [sys.executable, str(script), "--permission-mode", "manual"]

    def starts(self):
        log = self.home / "starts.jsonl"
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def test_background_writer_starts_once_without_a_terminal_and_is_confirmed_by_nonce(self):
        client = self.fake_client("print('backgrounded 44ef2d3c\\n  claude attach 44ef2d3c    open in this terminal')")
        _, _, _, launch, run = self.reserve("background", claude_code=client)
        nonce = launch["session_identity"]["writer_nonce"]
        worktree = Path(launch["worktree"]).resolve()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            first = run()
        self.assertEqual((first["status"], first["background_id"]), ("starting", "44ef2d3c"))
        started, = self.starts()
        # Only the owner's own flags set permissions, and no ID is passed because --bg ignores it.
        self.assertEqual(started["argv"][:4], ["--permission-mode", "manual", "--no-chrome", "--bg"])
        self.assertEqual(started["argv"][6:], [claude_code.prompt(nonce)])
        self.assertEqual(Path(started["cwd"]).resolve(), worktree)
        self.assertFalse(started["marked"])
        self.assertEqual(claude_code.kickoff_path(worktree).read_text(encoding="utf-8"), launch["kickoff"])
        self.assertEqual(run()["status"], "pending")
        self.assertEqual(len(self.starts()), 1)
        self.record(launch, APP_TRANSCRIPT)
        confirmed = run()
        self.assertEqual((confirmed["status"], confirmed["session_id"]), ("confirmed", APP_TRANSCRIPT))
        self.assertEqual(run(restart=True)["session_id"], APP_TRANSCRIPT)
        self.assertEqual(len(self.starts()), 1)

    def test_refused_background_start_is_retryable_and_an_unknown_one_is_not(self):
        refuse = self.fake_client("sys.exit('Workspace not trusted. Run claude there once.')")
        _, _, _, launch, run = self.reserve("background", claude_code=refuse)
        for _ in range(2):
            with self.assertRaisesRegex(ShiftError, "Workspace not trusted"):
                run()
        self.assertFalse(claude_code.kickoff_path(launch["worktree"]).exists())
        with self.assertRaisesRegex(ShiftError, "not found"):
            run(config={"claude_code": ["missing-claude"]})
        for body in ("time.sleep(30)", "sys.exit(1)", "print('started')"):
            with self.subTest(body=body):
                client = self.fake_client(body)
                with mock.patch.object(claude_code, "BACKGROUND_TIMEOUT_SECONDS", 2):
                    self.assertEqual(run(config={"claude_code": client}, restart=True)["status"], "pending")
                count = len(self.starts())
                self.assertEqual(run(config={"claude_code": client})["status"], "pending")
                self.assertEqual(len(self.starts()), count)

    def test_app_captain_takes_over_a_terminal_captain_with_its_writer(self):
        config, terminal, item, launch, run = self.reserve("terminal")
        with mock.patch.object(claude_code, "subprocess"):
            run()
        self.record(launch, claude_code.session_id_for(launch["session_identity"]["writer_nonce"]))
        writer = run()["writer"]
        shift.handoff(self.api, self.charter, terminal["id"], "moving to the app", "phx shift")
        app = shift.start(self.api, self.charter, APP_TRANSCRIPT, terminal["id"], runtime=RUNTIME,
                          config={**config, "claude_code_launch": "app"})["captain"]
        self.assertEqual((app["session_ref"], app["parent_id"]),
                         (f"claude-code://sessions/{APP_TRANSCRIPT}", terminal["id"]))
        kept = self.api(f"/v1/items/{item['id']}/executions/{launch['execution_id']}/writer", method="PATCH", body={
            "captain_id": app["id"], "writer_id": writer["id"], "state": "busy"})["writer"]
        self.assertEqual((kept["session_id"], kept["ended_at"]), (writer["session_id"], None))
        self.assertTrue(Path(launch["worktree"]).is_dir())

    def ok(self, route, token, body=None):
        status, response = self.request(route, token, body)
        self.assertEqual(status, 200, response)
        return response


if __name__ == "__main__":
    unittest.main()
