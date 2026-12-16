import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from phalanx import codex_threads, shift, shift_cli
from phalanx.charter import ShiftError


# A durable app-server stand-in: threads persist in a state file across client connections,
# and thread/list, like Codex, omits threads that have not recorded a first message.
FAKE_APP_SERVER = r"""
import json, sys
state_path = sys.argv[1]
state = json.load(open(state_path, encoding="utf-8"))
def save():
    json.dump(state, open(state_path, "w", encoding="utf-8"))
for line in sys.stdin:
    message = json.loads(line)
    method, params = message.get("method"), message.get("params") or {}
    if "id" not in message:
        continue
    state["calls"].append([method, params]); save()
    result = {}
    if method == "thread/list":
        result = {"data": [t for t in state["threads"] if t["cwd"] in params["cwd"] and t["turns"]],
                  "nextCursor": None}
    elif method == "thread/read":
        result = {"thread": next(t for t in state["threads"] if t["id"] == params["threadId"])}
    elif method == "thread/start":
        thread = {"id": f"thread-{len(state['threads'])}", "cwd": params["cwd"], "turns": []}
        state["threads"].append(thread); save()
        result = {"thread": thread}
    elif method == "turn/start":
        thread = next(t for t in state["threads"] if t["id"] == params["threadId"])
        thread["turns"].append({"items": [{"type": "userMessage", "content": params["input"]}]}); save()
        result = {"turn": {"id": "turn-1", "status": "inProgress"}}
    elif method == "thread/archive" and params["threadId"] == "missing":
        print(json.dumps({"id": message["id"], "error": {"message": "thread not found"}}), flush=True)
        continue
    print(json.dumps({"id": message["id"], "result": result}), flush=True)
"""


class CodexThreadTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.worktree = self.root / "item"
        subprocess.run(["git", "init", "-q", str(self.worktree)], check=True)
        self.worktree = str(self.worktree.resolve())
        self.state = self.root / "state.json"
        self.state.write_text(json.dumps({"threads": [], "calls": []}), encoding="utf-8")
        script = self.root / "fake_app_server.py"
        script.write_text(FAKE_APP_SERVER, encoding="utf-8")
        self.command = [sys.executable, str(script), str(self.state)]
        self.launch = {"worktree": self.worktree, "session_name": "phx item",
                       "session_identity": {"writer_nonce": "nonce-1"},
                       "kickoff": "Work the item.\n- Writer nonce: nonce-1\n"}

    def recorded(self):
        return json.loads(self.state.read_text(encoding="utf-8"))

    def seed(self, thread_id, text):
        state = self.recorded()
        state["threads"].append({"id": thread_id, "cwd": self.worktree, "turns": [
            {"items": [{"type": "userMessage", "content": [{"type": "text", "text": text}]}]}]})
        self.state.write_text(json.dumps(state), encoding="utf-8")

    def open(self):
        return codex_threads.open_worker_thread(self.launch, command=self.command, timeout=30)

    def test_starts_a_projectless_thread_at_the_worktree_and_retry_reuses_it(self):
        first = self.open()
        calls = dict((method, params) for method, params in self.recorded()["calls"])
        self.assertEqual(calls["thread/start"], {"cwd": self.worktree, "sandbox": "workspace-write",
                                                 "approvalPolicy": "on-request"})
        policy = calls["turn/start"]["sandboxPolicy"]
        self.assertEqual((policy["type"], policy["writableRoots"][0]), ("workspaceWrite", self.worktree))
        self.assertEqual(calls["turn/start"]["input"], [{"type": "text", "text": self.launch["kickoff"]}])
        second = self.open()
        self.assertEqual((first["reused"], second["reused"]), (False, True))
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertEqual([m for m, _ in self.recorded()["calls"]].count("thread/start"), 1)

    def test_recovers_by_nonce_and_ignores_other_writers_threads(self):
        self.seed("replaced-writer", "Writer nonce: nonce-0")
        self.seed("interrupted-launch", self.launch["kickoff"])
        result = self.open()
        self.assertEqual((result["session_id"], result["reused"]), ("interrupted-launch", True))
        self.assertNotIn("thread/start", [m for m, _ in self.recorded()["calls"]])

    def test_refuses_duplicates_and_kickoffs_without_the_nonce(self):
        self.seed("a", self.launch["kickoff"])
        self.seed("b", self.launch["kickoff"])
        with self.assertRaisesRegex(ShiftError, "More than one Codex thread"):
            self.open()
        self.launch["kickoff"] = "Work the item."
        with self.assertRaisesRegex(ShiftError, "full writer nonce"):
            self.open()

    def test_cli_confirms_the_reserved_writer_with_the_thread(self):
        from argparse import Namespace
        launch = {**self.launch, "item_id": "item-1", "execution_id": "exec-1", "writer": {"id": "writer-1"}}
        launch_file = self.root / "launch.json"
        launch_file.write_text(json.dumps(launch), encoding="utf-8")
        calls = []
        api = lambda route, **kwargs: calls.append((route, kwargs)) or {"writer": {"id": "writer-1"}}
        args = Namespace(captain="captain-1", launch=launch_file, timeout=30)
        config = {"runtime": "codex", "codex_app_server": self.command}
        result = shift_cli._codex_thread_command(api, config, args)
        self.assertEqual(calls, [("/v1/items/item-1/executions/exec-1/writer", {"method": "PATCH", "body": {
            "captain_id": "captain-1", "writer_id": "writer-1", "session_id": result["thread"]["session_id"]}})])
        with self.assertRaisesRegex(ShiftError, "runtime is codex"):
            shift_cli._codex_thread_command(api, {"runtime": "copilot-app"}, args)

    def test_captain_cli_starts_and_names_keeper_and_successor_threads(self):
        from argparse import Namespace
        config = {"runtime": "codex", "codex_app_server": self.command, "shift_command": "phx shift"}
        handoff = self.root / "handoff.json"
        kickoff = "Register with --parent ending-captain and follow First wake."
        handoff.write_text(json.dumps({"captain": {"id": "ending-captain"}, "successors": [],
                                      "session_name": "phx successor", "kickoff": kickoff}), encoding="utf-8")
        for file, parent, expected_name, expected_kickoff in (
            (None, "stale-captain", "phx captain keeper", "--parent stale-captain"),
            (handoff, None, "phx successor", kickoff),
        ):
            with self.subTest(name=expected_name):
                args = Namespace(cwd=self.worktree, handoff=file, parent=parent)
                result = shift_cli._codex_captain_command(config, args)
                calls = dict(self.recorded()["calls"])
                self.assertEqual(calls["thread/name/set"], {"threadId": result["session_id"],
                                                           "name": expected_name})
                first_input = calls["turn/start"]["input"][0]["text"]
                if file:
                    self.assertEqual(first_input.split("\n\n", 1)[1], expected_kickoff)
                else:
                    self.assertIn(expected_kickoff, first_input)
                self.assertEqual(calls["turn/start"]["sandboxPolicy"]["writableRoots"], [self.worktree])
                retry = shift_cli._codex_captain_command(config, args)
                self.assertTrue(retry["reused"])
                self.assertEqual(retry["session_id"], result["session_id"])
        self.assertEqual([m for m, _ in self.recorded()["calls"]].count("turn/start"), 2)

    def test_archive_cli_checks_preservation_and_only_records_confirmed_archive(self):
        from argparse import Namespace
        config = {"runtime": "codex", "codex_app_server": self.command}
        args = Namespace(session="writer-thread", by="creator", item="item-1", worktree=None, no_worktree=False)

        def api(route, *, method, body):
            self.assertEqual((route, method), ("/v1/session-archives", "PUT"))
            return body

        with patch.object(shift_cli, "archive_check", return_value={"can_archive": False}) as check:
            self.assertFalse(shift_cli._codex_archive_command(api, config, {}, args)["can_archive"])
            self.assertEqual(self.recorded()["calls"], [])
            check.return_value = {"can_archive": True}
            receipt = shift_cli._codex_archive_command(api, config, {}, args)
            self.assertIn(["thread/archive", {"threadId": args.session}], self.recorded()["calls"])
            self.assertEqual((receipt["outcome"], receipt["reported_by"]), ("archived", "creator"))
            args.session = "missing"
            refused = shift_cli._codex_archive_command(api, config, {}, args)
            self.assertEqual(refused["outcome"], "refused")
            self.assertIn("thread not found", refused["reason"])

    def test_codex_runtime_needs_no_session_workspace(self):
        checkout = str(self.root)
        mapping = {"checkout": checkout, "base_branch": "main"}
        self.assertIsNone(shift._mapping_block({"runtime": "codex"}, "repo", mapping))
        self.assertIn("session_workspace", shift._mapping_block({"runtime": "copilot-app"}, "repo", mapping))


if __name__ == "__main__":
    unittest.main()
