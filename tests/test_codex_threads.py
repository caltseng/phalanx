from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest

from phalanx import codex_threads, shift, shift_cli
from phalanx.charter import ShiftError


# A durable app-server stand-in: threads persist in a state file across client connections,
# and thread/list, like Codex, omits threads that have not recorded a first message.
FAKE_APP_SERVER = r"""
import json, sys
state_path = sys.argv[1]
state = json.load(open(state_path, encoding="utf-8"))
experimental = False
def save():
    json.dump(state, open(state_path, "w", encoding="utf-8"))
for line in sys.stdin:
    message = json.loads(line)
    method, params = message.get("method"), message.get("params") or {}
    if "id" not in message:
        continue
    state["calls"].append([method, params]); save()
    result = {}
    if method == "initialize":
        experimental = params.get("capabilities", {}).get("experimentalApi") is True
    elif method == "thread/list":
        result = {"data": [{"id": t["id"], "cwd": t["cwd"]} for t in state["threads"]
                           if t["cwd"] in params["cwd"] and t["turns"]],
                  "nextCursor": None}
    elif method == "thread/read":
        result = {"thread": next(t for t in state["threads"] if t["id"] == params["threadId"])}
    elif method == "thread/turns/list":
        error = state.get("turn_list_error")
        if not error and not experimental:
            error = {"code": -32600, "message": "thread/turns/list requires experimentalApi"}
        if error:
            print(json.dumps({"id": message["id"], "error": error}), flush=True)
            continue
        turns = next(t["turns"] for t in state["threads"] if t["id"] == params["threadId"])
        if params.get("sortDirection", "desc") == "desc":
            turns = turns[::-1]
        result = {"data": turns[:params.get("limit")]}
    elif method == "thread/start":
        thread = {"id": f"thread-{len(state['threads'])}", "cwd": params["cwd"], "turns": []}
        state["threads"].append(thread); save()
        result = {"thread": thread}
    elif method == "turn/start":
        thread = next(t for t in state["threads"] if t["id"] == params["threadId"])
        thread["turns"].append({"items": [{"type": "userMessage", "content": params["input"]}]}); save()
        result = {"turn": {"id": "turn-1", "status": "inProgress"}}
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

    def seed(self, thread_id, *messages):
        state = self.recorded()
        state["threads"].append({"id": thread_id, "cwd": self.worktree, "turns": [
            {"items": [{"type": "userMessage", "content": [{"type": "text", "text": text}]}]}
            for text in messages]})
        self.state.write_text(json.dumps(state), encoding="utf-8")

    def open(self):
        return codex_threads.open_worker_thread(self.launch, command=self.command, timeout=30)

    def test_starts_a_projectless_thread_at_the_worktree_and_retry_reuses_it(self):
        checkout = Path(self.worktree)
        linked = self.root / "linked"
        subprocess.run(["git", "-C", str(checkout), "-c", "user.name=Tests", "-c",
                        "user.email=tests@example.invalid", "commit", "-qm", "seed", "--allow-empty"], check=True)
        subprocess.run(["git", "-C", str(checkout), "worktree", "add", "-q", "--detach", str(linked)], check=True)
        linked = linked.resolve()
        self.worktree = self.launch["worktree"] = str(linked)
        common_dir = checkout / ".git"
        roots = [linked, common_dir / "worktrees" / "linked", common_dir]

        first = self.open()
        calls = dict((method, params) for method, params in self.recorded()["calls"])
        thread = calls["thread/start"]
        self.assertEqual((thread["cwd"], thread["sandbox"], thread["approvalPolicy"]),
                         (self.worktree, "workspace-write", "never"))
        config = thread["config"]
        self.assertEqual(list(map(Path, config["sandbox_workspace_write.writable_roots"])), roots)
        self.assertIs(config["sandbox_workspace_write.network_access"], True)
        turn = calls["turn/start"]
        self.assertEqual(turn["approvalPolicy"], "never")
        policy = turn["sandboxPolicy"]
        self.assertEqual(policy["type"], "workspaceWrite")
        self.assertEqual(list(map(Path, policy["writableRoots"])), roots)
        self.assertIs(policy["networkAccess"], True)
        self.assertEqual(turn["input"], [{"type": "text", "text": self.launch["kickoff"]}])
        self.assertEqual(calls["thread/turns/list"], {
            "threadId": first["session_id"], "limit": 1, "sortDirection": "asc", "itemsView": "full",
        })
        second = self.open()
        self.assertEqual((first["reused"], second["reused"]), (False, True))
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertEqual([m for m, _ in self.recorded()["calls"]].count("thread/start"), 1)

    def test_recovers_by_nonce_and_ignores_other_writers_threads(self):
        self.seed("replaced-writer", "Writer nonce: nonce-0", self.launch["kickoff"])
        self.seed("interrupted-launch", self.launch["kickoff"], "Follow-up")
        result = self.open()
        self.assertEqual((result["session_id"], result["reused"]), ("interrupted-launch", True))
        calls = [(method, params) for method, params in self.recorded()["calls"] if method != "initialize"]
        self.assertEqual(calls, [
            ("thread/list", {"cwd": self.worktree, "limit": 100}),
            *[("thread/turns/list", {"threadId": thread_id, "limit": 1,
                                     "sortDirection": "asc", "itemsView": "full"})
              for thread_id in ("replaced-writer", "interrupted-launch")],
        ])

    def test_refuses_duplicates_and_kickoffs_without_the_nonce(self):
        self.seed("a", self.launch["kickoff"])
        self.seed("b", self.launch["kickoff"])
        with self.assertRaisesRegex(ShiftError, "More than one Codex thread"):
            self.open()
        self.launch["kickoff"] = "Work the item."
        with self.assertRaisesRegex(ShiftError, "full writer nonce"):
            self.open()

    def test_legacy_turn_list_falls_back_only_for_an_unknown_method(self):
        self.seed("legacy-thread", self.launch["kickoff"])
        for message in ("Invalid request: unknown variant `thread/turns/list`", "Invalid request: bad limit"):
            with self.subTest(message=message):
                state = self.recorded()
                state["calls"] = []
                state["turn_list_error"] = {"code": -32600, "message": message}
                self.state.write_text(json.dumps(state), encoding="utf-8")
                if "unknown variant" in message:
                    self.assertEqual(self.open()["session_id"], "legacy-thread")
                    self.assertIn("thread/read", [m for m, _ in self.recorded()["calls"]])
                else:
                    with self.assertRaisesRegex(ShiftError, "bad limit"):
                        self.open()
                    self.assertNotIn("thread/read", [m for m, _ in self.recorded()["calls"]])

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
        config = {"runtime": "codex", "codex_app_server": self.command}
        home = self.root / "private muster"
        home.mkdir()
        handoff = self.root / "handoff.json"
        kickoff = "Register with --parent ending-captain and follow First wake."
        handoff.write_text(json.dumps({"captain": {"id": "ending-captain"}, "successors": [],
                                      "session_name": "phx successor", "kickoff": kickoff}), encoding="utf-8")
        for file, parent, expected_name, expected_kickoff in (
            (None, "stale-captain", "phx captain keeper", "--parent stale-captain"),
            (handoff, None, "phx successor", kickoff),
        ):
            with self.subTest(name=expected_name):
                args = Namespace(cwd=self.worktree, handoff=file, parent=parent, config=home / "shift.json")
                result = shift_cli._codex_captain_command(config, args, home)
                retry = shift_cli._codex_captain_command(config, args, home)
                calls = dict(self.recorded()["calls"])
                self.assertEqual(calls["thread/name/set"], {"threadId": result["session_id"],
                                                           "name": expected_name})
                self.assertEqual(calls["thread/start"]["approvalPolicy"], "on-request")
                self.assertEqual(calls["turn/start"]["approvalPolicy"], "on-request")
                first_input = calls["turn/start"]["input"][0]["text"]
                if file:
                    self.assertEqual(first_input.split("\n\n", 1)[1], expected_kickoff)
                else:
                    self.assertIn(expected_kickoff, first_input)
                    self.assertIn(f'`python -m phalanx shift --home "{home}"`', first_input)
                self.assertEqual(calls["turn/start"]["sandboxPolicy"]["writableRoots"], [self.worktree])
                self.assertTrue(retry["reused"])
                self.assertEqual(retry["session_id"], result["session_id"])
        self.assertEqual([m for m, _ in self.recorded()["calls"]].count("turn/start"), 2)

    def test_overlapping_keeper_launches_reuse_one_thread_per_config(self):
        begin = Barrier(2, timeout=10)

        def launch(config):
            return codex_threads.open_captain_thread(
                self.worktree, f"Use {config}", "phx captain keeper", None,
                config_path=self.root / config, command=self.command, timeout=30)

        def concurrent_launch():
            begin.wait()
            return launch("first.json")

        with ThreadPoolExecutor(2) as pool:
            launches = [pool.submit(concurrent_launch) for _ in range(2)]
            first, second = [future.result() for future in launches]
        other = launch("other.json")
        self.assertEqual(first["session_id"], second["session_id"])
        self.assertEqual(sorted([first["reused"], second["reused"]]), [False, True])
        self.assertNotEqual(first["session_id"], other["session_id"])
        self.assertEqual([m for m, _ in self.recorded()["calls"]].count("turn/start"), 2)

    def test_codex_runtime_needs_no_session_workspace(self):
        checkout = str(self.root)
        mapping = {"checkout": checkout, "base_branch": "main"}
        self.assertIsNone(shift._mapping_block({"runtime": "codex"}, "repo", mapping))
        self.assertIn("session_workspace", shift._mapping_block({"runtime": "copilot-app"}, "repo", mapping))

    def test_workspace_runtime_cannot_launch_with_starter_placeholder(self):
        mapping = {"checkout": str(self.root), "base_branch": "main"}
        config = {"runtime": "copilot-app", "session_workspace": "SET_NATIVE_WORKSPACE"}
        self.assertIn("session_workspace", shift._mapping_block(config, "repo", mapping))


if __name__ == "__main__":
    unittest.main()
