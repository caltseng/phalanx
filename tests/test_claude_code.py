"""Claude Code adapter contract: shared stage/recovery suites plus the adapter's own paths."""

from argparse import Namespace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from phalanx import claude_code, shift, shift_cli, usage_collection
from phalanx.charter import ShiftError
from phalanx.session_links import session_reference

from fixtures import OWNER, RUNNER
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
            self.assertTrue(claude_code.start(["claude", "x"], self.home, ["wt", "-d", "."]))
        self.assertEqual(process.Popen.call_args.args[0], ["wt", "-d", ".", "claude", "x"])
        self.assertEqual(process.Popen.call_args.kwargs["cwd"], self.home)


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
            restarted = shift_cli._claude_writer_command(
                self.api, dict(self.config, claude_code_terminal=["term"]), Namespace(**{**vars(args), "restart": True}))
            self.assertEqual(restarted["status"], "starting")
            self.assertEqual(popen.call_args.args[0][:2], ["term", "claude"])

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
