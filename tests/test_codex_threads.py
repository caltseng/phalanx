from concurrent.futures import ThreadPoolExecutor
import json
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Barrier, Thread
import unittest
from unittest import mock

from phalanx import codex_install, codex_socket, codex_threads, shift, shift_cli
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
        result = {"platformOs": "windows"}
    elif method == "windowsSandbox/readiness":
        if "readiness" not in state:
            print(json.dumps({"id": message["id"], "error": {"code": -32601}}), flush=True)
            continue
        result = {"status": state["readiness"]}
    elif method == "experimentalFeature/list":
        if "features" not in state:
            print(json.dumps({"id": message["id"], "error": {
                "code": -32600, "message": f"Invalid request: unknown variant `{method}`"}}), flush=True)
            continue
        result = {"data": [{"name": name, "enabled": on} for name, on in state["features"].items()]}
    elif method == "thread/list":
        result = {"data": [{"id": t["id"], "cwd": t["cwd"]} for t in state["threads"]
                           if t["cwd"] in params["cwd"] and t["turns"]],
                  "nextCursor": None}
    elif method in ("thread/read", "thread/resume"):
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
        turn_id = f"turn-{len(thread['turns']) + 1}"
        thread["turns"].append({"id": turn_id, "status": "completed", "items": [
            {"type": "userMessage", "content": params["input"]}]}); save()
        result = {"turn": {"id": turn_id, "status": "inProgress"}}
    print(json.dumps({"id": message["id"], "result": result}), flush=True)
"""


def unix_listener(path):
    if not hasattr(socket, "AF_UNIX"):
        return windows_unix_listener(path)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(os.fspath(path))
        listener.listen()
    except BaseException:
        listener.close()
        raise
    return listener


def windows_unix_listener(path):
    import ctypes
    from select import select
    import struct

    winsock = ctypes.WinDLL("Ws2_32.dll")
    bind = winsock.bind
    bind.argtypes = [ctypes.c_size_t, ctypes.c_char_p, ctypes.c_int]
    accept = winsock.accept
    accept.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    accept.restype = ctypes.c_size_t

    class Listener(socket.socket):
        def accept(self):
            # Windows CPython cannot decode an AF_UNIX peer address. The fixture doesn't need it.
            if self.gettimeout() is not None and not select([self], [], [], self.gettimeout())[0]:
                raise TimeoutError("Unix fixture accept timed out")
            descriptor = accept(self.fileno(), None, None)
            if descriptor == ctypes.c_size_t(-1).value:
                raise ctypes.WinError(winsock.WSAGetLastError())
            return socket.socket(1, socket.SOCK_STREAM, fileno=descriptor), None

    listener = Listener(1, socket.SOCK_STREAM)
    try:
        address = struct.pack("=H108s", 1, str(path).encode("utf-8"))
        if bind(listener.fileno(), address, len(address)):
            raise ctypes.WinError(winsock.WSAGetLastError())
        listener.listen()
    except BaseException:
        listener.close()
        raise
    return listener


class CodexSocketTest(unittest.TestCase):
    def listener(self, path):
        try:
            return unix_listener(path)
        except PermissionError as error:
            if getattr(error, "winerror", None) != 10013 or os.getenv("GITHUB_ACTIONS"):
                raise
            self.skipTest("local Windows sandbox denies binding a synthetic Unix socket")

    def test_connects_to_a_private_unix_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "codex.sock"
            with self.listener(path) as listener, codex_socket.connect(path, 2) as client:
                listener.settimeout(2)
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(2)
                    client.sendall(b"ready")
                    self.assertEqual(peer.recv(5), b"ready")

    @unittest.skipUnless(importlib.util.find_spec("websockets"), "runtime dependency unavailable in local checks")
    def test_readiness_uses_websocket_handshake_and_reconnects(self):
        from websockets.sync.server import unix_serve

        calls, peers, peer_process = [], [], codex_install.peer_process

        def inspect(client):
            peers.append(peer_process(client))
            return peers[-1]

        def handle(conn):
            for raw in conn:
                msg = json.loads(raw)
                method = msg["method"]
                calls.append(method)
                if method == "initialize":
                    reply = {"platformOs": "windows"}
                elif method == "windowsSandbox/readiness":
                    reply = {"status": "ready"}
                else:
                    continue
                conn.send(json.dumps({"id": msg["id"], "result": reply}))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "codex.sock"
            with self.listener(path) as listener, unix_serve(handle, sock=listener) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with mock.patch.object(codex_install, "peer_process", inspect):
                        for _ in range(2):
                            self.assertEqual(codex_threads.readiness(socket_path=path), {
                                "app_server": "reachable", "windows_sandbox": "ready", "blocker": None})
                finally:
                    server.shutdown()
                    thread.join(2)
        self.assertEqual(calls, ["initialize", "initialized", "windowsSandbox/readiness"] * 2)
        # This process serves the fixture socket.
        self.assertEqual(peers, [codex_install.process_image(os.getpid()) if os.name == "nt" else None] * 2)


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
            {"id": f"turn-{index}", "status": "failed",
             "items": [{"type": "userMessage", "content": [{"type": "text", "text": text}]}]}
            for index, text in enumerate(messages, 1)]})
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

    def cli_fixture(self, *, session=None):
        from argparse import Namespace
        writer = {"id": "writer-1", "runtime": "codex", "nonce": "nonce-1", "captain_id": "captain-1",
                  "state": "busy" if session else "launching", "session_id": session}
        launch = {**self.launch, "item_id": "item-1", "execution_id": "exec-1", "writer": writer}
        launch_file = self.root / "launch.json"
        launch_file.write_text(json.dumps(launch), encoding="utf-8")
        shift.credential_path(self.worktree).write_text(json.dumps({"nonce": "nonce-1", "token": "fake"}),
                                                        encoding="utf-8")
        calls = []

        def api(route, **kwargs):
            calls.append((route, kwargs))
            if route.startswith("/v1/operator/"):
                return {"item": {"id": "exec-1", "writer": writer}}
            if route == "/v1/items/item-1":
                return {"execution": {"id": "exec-1", "state": {}}}
            return {"writer": writer}

        args = Namespace(captain="captain-1", launch=launch_file)
        config = {"runtime": "codex", "codex_app_server": self.command}
        return api, config, args, calls

    def test_cli_confirms_the_reserved_writer_with_the_thread(self):
        api, config, args, calls = self.cli_fixture()
        result = shift_cli._codex_thread_command(api, config, args)
        self.assertEqual(calls[-1], ("/v1/items/item-1/executions/exec-1/writer", {"method": "PATCH", "body": {
            "captain_id": "captain-1", "writer_id": "writer-1", "session_id": result["thread"]["session_id"]}}))
        self.assertEqual(result["runtime_readiness"]["windows_sandbox"], "unsupported")
        with self.assertRaisesRegex(ShiftError, "runtime is codex"):
            shift_cli._codex_thread_command(api, {"runtime": "copilot-app"}, args)

    def test_confirmed_thread_recovers_in_place_after_native_readiness_returns(self):
        self.seed("bound-thread", self.launch["kickoff"])
        api, config, args, calls = self.cli_fixture(session="bound-thread")
        args.resume_after = "turn-1"
        credential = shift.credential_path(self.worktree)
        original = credential.read_bytes()
        state = dict(self.recorded(), readiness="updateRequired")
        self.state.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaisesRegex(ShiftError, "updateRequired"):
            shift_cli._codex_thread_command(api, config, args)
        self.assertEqual(calls[-1][1]["body"]["action"], "runtime_failed")
        self.assertEqual([method for method, _ in self.recorded()["calls"]],
                         ["initialize", "windowsSandbox/readiness"])
        state = dict(self.recorded(), readiness="ready")
        self.state.write_text(json.dumps(state), encoding="utf-8")
        args.captain = "successor-captain"
        for outcome in ("started", "already_sent"):
            result = shift_cli._codex_thread_command(api, config, args)
            self.assertEqual(result["thread"]["recovery"], outcome)
            self.assertEqual(result["writer"]["session_id"], "bound-thread")
        methods = [method for method, _ in self.recorded()["calls"]]
        self.assertNotIn("thread/start", methods)
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertFalse(any(call.get("method") == "PATCH" for _, call in calls))
        self.assertEqual(credential.read_bytes(), original)
        self.assertEqual(calls[-1][1]["body"]["action"], "runtime_recovered")
        self.assertEqual(calls[-1][1]["body"]["captain_id"], "successor-captain")

    def installation(self, name, *, host=True):
        directory = self.root / name
        directory.mkdir()
        (directory / "codex.exe").touch()
        if host:
            (directory / codex_install.COMMAND_HOST).touch()
        return directory

    def readiness_from(self, image, command_line="codex.exe app-server", **state):
        self.state.write_text(json.dumps({**self.recorded(), "readiness": "ready", **state}), encoding="utf-8")
        peer = image and (str(image), command_line)
        with mock.patch.object(codex_install, "peer_process", return_value=peer):
            return codex_threads.readiness(command=self.command, timeout=30)

    def test_removed_installation_blocks_a_reachable_server(self):
        enabled = {"code_mode_host": True}
        removed = self.readiness_from(self.root / "removed" / "codex.exe", features=enabled)
        self.assertEqual((removed["app_server"], removed["windows_sandbox"]), ("stale_installation", "ready"))
        self.assertIn("installed executable is missing", removed["blocker"])
        self.assertIn("Recover a stale Windows app-server", removed["blocker"])
        partial = self.installation("partial", host=False) / "codex.exe"
        hostless = self.readiness_from(partial, features=enabled)
        self.assertEqual(hostless["app_server"], "stale_installation")
        self.assertIn(codex_install.COMMAND_HOST, hostless["blocker"])
        for result in (removed, hostless):
            self.assertLessEqual(len(result["blocker"]), 512)
            self.assertNotIn(str(self.root), result["blocker"])
        # The installation repair outranks a sandbox symptom.
        both = self.readiness_from(partial, features=enabled, readiness="updateRequired")
        self.assertEqual(both["app_server"], "stale_installation")

    def test_healthy_or_unknown_installations_stay_eligible(self):
        healthy = {"app_server": "reachable", "windows_sandbox": "ready", "blocker": None}
        enabled = {"code_mode_host": True}
        current = self.installation("current") / "codex.exe"
        hostless = self.installation("hostless", host=False) / "codex.exe"
        packaged = self.installation("package", host=False)
        (packaged / "bin").mkdir()
        (packaged / "codex-resources").mkdir()
        (packaged / "bin" / "codex.exe").touch()
        (packaged / "codex-resources" / codex_install.COMMAND_HOST).touch()
        cases = {
            "current installation": (current, {"features": enabled}),
            "package layout": (packaged / "bin" / "codex.exe", {"features": enabled}),
            "host feature off": (hostless, {"features": {"code_mode_host": False}}),
            "uninspectable process or remote transport": (None, {"features": enabled}),
            "relay": (self.root / "gone" / "ssh.exe", {"features": enabled}),
            "remote host": (hostless, {"features": enabled,
                                       "command_line": "codex.exe app-server --code-mode-host=https://host"}),
            "unreadable command line": (hostless, {"features": enabled, "command_line": None}),
        }
        for name, (image, options) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.readiness_from(image, **options), healthy)
        state = self.recorded()
        del state["features"]
        self.state.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.readiness_from(hostless), healthy)
        denied = PermissionError(13, "Access is denied")
        with mock.patch.object(codex_install.os, "stat", side_effect=denied):
            self.assertIsNone(codex_install._exists(current))

    @unittest.skipUnless(os.name == "nt", "Windows process inspection")
    def test_process_image_keeps_the_path_an_updater_moved(self):
        installed = self.root / "installed"
        installed.mkdir()
        executable = installed / "codex.exe"
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", executable)
        process = subprocess.Popen([str(executable), "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL)
        try:
            image, command_line = codex_install.process_image(process.pid)
            self.assertIs(codex_install._exists(image), True)
            self.assertIn("-n 60", command_line)
            executable.rename(self.root / "moved.exe")
            installed.rmdir()
            image, _ = codex_install.process_image(process.pid)
            self.assertEqual(os.path.basename(image), "codex.exe")
            self.assertIs(codex_install._exists(image), False)
        finally:
            process.kill()
            process.wait()
        self.assertIsNone(codex_install.process_image(0))

    def test_replacing_a_stale_server_resumes_the_same_native_thread(self):
        self.seed("bound-thread", self.launch["kickoff"])
        self.state.write_text(json.dumps({**self.recorded(), "readiness": "ready",
                                          "features": {"code_mode_host": True}}), encoding="utf-8")
        api, config, args, calls = self.cli_fixture(session="bound-thread")
        args.resume_after = "turn-1"
        removed, current = self.root / "removed" / "codex.exe", self.installation("current") / "codex.exe"
        with mock.patch.object(codex_install, "peer_process", return_value=(str(removed), "")) as peer:
            with self.assertRaisesRegex(ShiftError, "installed executable is missing"):
                shift_cli._codex_thread_command(api, config, args)
            self.assertEqual(calls[-1][1]["body"]["action"], "runtime_failed")
            self.assertNotIn("turn/start", [method for method, _ in self.recorded()["calls"]])
            peer.return_value = (str(current), "")
            result = shift_cli._codex_thread_command(api, config, args)
        self.assertEqual((result["thread"]["session_id"], result["thread"]["recovery"]), ("bound-thread", "started"))
        self.assertEqual(result["writer"]["session_id"], "bound-thread")
        self.assertEqual([thread["id"] for thread in self.recorded()["threads"]], ["bound-thread"])
        self.assertNotIn("thread/start", [method for method, _ in self.recorded()["calls"]])
        self.assertFalse(any(call.get("method") == "PATCH" for _, call in calls))

    def test_missing_confirmed_thread_cannot_be_replaced_by_nonce_search(self):
        self.seed("other-thread", self.launch["kickoff"])
        with self.assertRaises(ShiftError):
            codex_threads.open_worker_thread(self.launch, command=self.command, bound_session="missing-thread")
        self.assertEqual([method for method, _ in self.recorded()["calls"]], ["initialize", "thread/read"])

    def test_unavailable_socket_or_incompatible_explicit_stdio_is_actionable(self):
        missing = codex_threads.readiness(socket_path=self.root / "missing.sock", timeout=1)
        self.assertEqual(missing["app_server"], "unavailable")
        self.assertIn("private Unix socket", missing["blocker"])
        mismatch = [sys.executable, "-c", "import sys; sys.stdin.readline(); print('HTTP/1.1 400 Bad Request')"]
        fault = codex_threads.readiness(command=mismatch, timeout=2)
        self.assertEqual(fault["app_server"], "protocol_mismatch")
        self.assertIn("JSONL", fault["blocker"])
        with self.assertRaisesRegex(ShiftError, "returned HTTP on the JSONL transport"):
            codex_threads.open_worker_thread(self.launch, command=mismatch, timeout=2)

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
