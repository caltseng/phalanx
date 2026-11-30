from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import socket
import signal
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from phalanx import store
from phalanx.store import APPLICATION_ID, connect, initialize, read_transaction, write_transaction
from cli_runner import run_cli
from timing import WAIT_SECONDS


OWNER = "o" * 32
RUNNER = "r" * 32


def git(path, *args):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=path, env=env, check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()


def digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def claim_stage(fixture, item_id, token, session_ref="fixture"):
    """Register or resume a real direct writer for HTTP lifecycle tests."""
    status, item = fixture.get(f"/v1/items/{item_id}", OWNER)
    fixture.assertEqual(status, 200, item)
    row = item["execution"]
    tokens = getattr(fixture, "_claim_tokens", {})
    key = (item_id, row["id"])
    if key not in tokens:
        status, captain = fixture.request("/v1/captains", RUNNER, {
            "session_ref": session_ref, "charter_revision": "test"})
        fixture.assertEqual(status, 201, captain)
        status, binding = fixture.request(
            f"/v1/items/{item_id}/executions/{row['id']}/writer", RUNNER, {
                "expected_version": row["version"], "captain_id": captain["id"],
                "runtime": "native", "nonce": token_urlsafe(16), "token_digest": digest(token)})
        tokens[key] = token
        fixture._claim_tokens = tokens
    else:
        status, binding = fixture.request("/v1/writer/attempt", tokens[key], method="POST")
    fixture.assertEqual(status, 200, binding)
    status, history = fixture.get(
        f"/v1/items/{item_id}/executions/{row['id']}/timeline", OWNER)
    fixture.assertEqual(status, 200, history)
    assignment = next(event["details"] for event in history
                      if event["event"] == "claim"
                      and event["attempt_id"] == binding["writer"]["attempt_id"])
    resume = next((event["details"] for event in history
                   if event["event"] == "reply" and event["version"] == binding["version"] - 1), None)
    return {"execution": {key: value for key, value in binding.items()
                          if key not in {"writer", "item_id"}},
            "attempt_id": binding["writer"]["attempt_id"],
            "dependencies": assignment["dependencies"],
            **({"input_reply": resume} if resume else {}),
            "item_id": item_id, "request": item}
# Loaded or hosted machines can stall a single fsync-heavy request or server start.
# Tests never assert on these timeouts.
REQUEST_TIMEOUT = STARTUP_TIMEOUT = WAIT_SECONDS

class ServerFixture:
    def wait_execution(self, item_id, status):
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            code, item = self.get(f"/v1/items/{item_id}", OWNER)
            self.assertEqual(code, 200, item)
            execution = item["execution"]
            if execution["state"]["status"] == status:
                return execution
            self.assertLess(time.monotonic(), deadline, execution)
            time.sleep(0.05)

    def start_server(self, path, **environment):
        if any(not isinstance(value, str) for value in environment.values()):
            raise TypeError("Go HTTP fixture environment values must be strings")
        binary = Path(os.environ["PHALANX_TEST_SERVER"]).resolve(strict=True)
        if not path.exists():
            initialize(path)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        env = {key: value for key, value in os.environ.items() if not key.startswith("PHALANX_")}
        env.update(PHALANX_DB=str(path), PHALANX_OWNER_TOKEN=OWNER,
                   PHALANX_RUNNER_TOKEN=RUNNER, PHALANX_LOCAL_BOARD="0")
        env.update(environment)
        log = path.with_suffix(".log")
        with log.open("a") as output:
            server = subprocess.Popen(
                [str(binary), "--host", "127.0.0.1", "--port", str(port),
                 "--assets", str(Path(__file__).resolve().parents[1] / "phalanx" / "static")],
                env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
        self.addCleanup(self.stop_server, server)
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while server.poll() is None and time.monotonic() < deadline:
            try:
                if self.request("/health", timeout=1) == (200, {"status": "ok"}):
                    return server
            except (URLError, TimeoutError):
                pass
            time.sleep(0.05)
        self.fail(log.read_text())

    @staticmethod
    def stop_server(server):
        if server.poll() is not None:
            return
        server.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
        try:
            server.wait(timeout=STARTUP_TIMEOUT)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=15)
            raise RuntimeError("Go HTTP fixture did not gracefully shut down") from None
        if server.returncode != 0:
            raise RuntimeError(f"Go HTTP fixture exited with {server.returncode}")

    def get(self, path, token=None):
        return self.request(path, token=token)

    def request(self, path, token=None, body=None, headers=None, *, method=None,
                timeout=REQUEST_TIMEOUT):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = urlopen(Request(self.url + path, data=data, headers=headers, method=method),
                               timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            if response.code == 401:
                self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
            if response.headers.get_content_type() == "application/json":
                return response.code, json.load(response)
            return response.code, response.read().decode("utf-8")


class BootstrapTest(ServerFixture, unittest.TestCase):
    def test_http_restart_backup_and_restore(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "live.sqlite3"
            saved = Path(directory) / "backup.sqlite3"
            restored = Path(directory) / "restored.sqlite3"
            with self.subTest("HTTP roles and live backup"):
                server = self.start_server(path)
                try:
                    for role, correct, wrong in (("owner", OWNER, RUNNER), ("runner", RUNNER, OWNER)):
                        route = f"/v1/{role}/status"
                        self.assertEqual(self.get(route, correct), (200, {"role": role}))
                        self.assertEqual(self.get(route, wrong)[0], 403)
                        self.assertEqual(self.get(route)[0], 401)
                        self.assertEqual(self.get(route, "invalid")[0], 401)
                    with connect(path) as db:
                        self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                        db.execute("CREATE TABLE sample (value TEXT)")
                        db.execute("INSERT INTO sample VALUES ('durable')")
                    self.run_cli(path, "backup", saved)
                    self.run_cli(path, "backup", saved, success=False)
                    with connect(path) as db:
                        db.execute("INSERT INTO sample VALUES ('after snapshot')")
                finally:
                    self.stop_server(server)

            self.run_cli(restored, "restore", saved)
            self.run_cli(path, "restore", saved, success=False)
            for db_path, expected in ((path, ["durable", "after snapshot"]), (restored, ["durable"])):
                with self.subTest(path=db_path.name):
                    server = self.start_server(db_path)
                    try:
                        with connect(db_path) as db:
                            self.assertEqual([row[0] for row in db.execute("SELECT value FROM sample ORDER BY rowid")],
                                             expected)
                    finally:
                        self.stop_server(server)

    def run_cli(self, database, command, argument, *, success=True):
        result = run_cli(
            ["server", command, str(argument)],
            env={"PHALANX_DB": str(database)},
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)


    def test_bootstrap_refuses_foreign_old_and_future_databases(self):
        with TemporaryDirectory() as directory:
            foreign = Path(directory) / "foreign.sqlite3"
            with connect(foreign, mode="rwc") as db:
                db.execute("CREATE TABLE other (value TEXT)")
            with self.assertRaises(ValueError):
                initialize(foreign)
            old = Path(directory) / "old.sqlite3"
            with connect(old, mode="rwc") as db:
                db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                db.execute("PRAGMA user_version = 1")
            with self.assertRaisesRegex(ValueError, "offline conversion"):
                initialize(old)
            future = Path(directory) / "future.sqlite3"
            initialize(future)
            with connect(future) as db:
                db.execute("PRAGMA user_version = 999")
            with self.assertRaises(ValueError):
                initialize(future)


    def test_serialized_transactions_commit_and_roll_back(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "writes.sqlite3"
            initialize(path)
            with write_transaction(path) as db:
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 3)
                self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 2000)
                db.execute("CREATE TABLE counter (value INTEGER)")
                db.execute("INSERT INTO counter VALUES (0)")

            with self.assertRaisesRegex(RuntimeError, "cancel write"):
                with write_transaction(path) as db:
                    db.execute("UPDATE counter SET value = -1")
                    raise RuntimeError("cancel write")

            def increment(_):
                with write_transaction(path) as db:
                    value = db.execute("SELECT value FROM counter").fetchone()[0]
                    db.execute("UPDATE counter SET value = ?", (value + 1,))

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(increment, range(32)))
            with connect(path, mode="ro") as db:
                self.assertEqual(db.execute("SELECT value FROM counter").fetchone()[0], 32)

    def test_reads_start_between_back_to_back_writes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reads.sqlite3"
            initialize(path)
            start = threading.Barrier(8)

            def write(_):
                start.wait(timeout=WAIT_SECONDS)
                for _ in range(4):
                    with write_transaction(path) as db:
                        # Hold the exclusive lock like a slow commit flush, then hand straight off.
                        db.execute("COMMIT")
                        db.execute("BEGIN EXCLUSIVE")
                        time.sleep(0.002)

            def read(_):
                slowest = 0.0
                start.wait(timeout=WAIT_SECONDS)
                for _ in range(24):
                    started = time.monotonic()
                    with read_transaction(path) as db:
                        db.execute("PRAGMA user_version").fetchone()
                    slowest = max(slowest, time.monotonic() - started)
                return slowest

            with ThreadPoolExecutor(max_workers=8) as pool:
                writers = [pool.submit(write, index) for index in range(6)]
                readers = list(pool.map(read, range(2)))
                for writer in writers:
                    writer.result()
            self.assertLess(max(readers), 1.0)

    def test_reader_starts_before_writers_queued_past_the_timeout(self):
        gate, order, release = store._Gate(), [], threading.Event()
        held = threading.Event()

        def hold():
            with gate.write():
                held.set()
                release.wait(WAIT_SECONDS)

        def write():
            with gate.write():
                order.append("write")

        def read():
            with gate.read_start():
                order.append("read")

        with patch.object(store, "BUSY_TIMEOUT", 0.01), ThreadPoolExecutor(max_workers=8) as pool:
            running = pool.submit(hold)
            self.assertTrue(held.wait(WAIT_SECONDS))
            writers = [pool.submit(write) for _ in range(5)]
            self.until(lambda: gate.writers == 5)
            # Under a deep write backlog, queued writers have already waited longer than the bound.
            time.sleep(0.03)
            reader = pool.submit(read)
            self.until(lambda: gate.queued == 1)
            release.set()
            for future in (running, reader, *writers):
                future.result(timeout=WAIT_SECONDS)
        self.assertEqual(order, ["read"] + ["write"] * 5)

    def test_reader_waits_out_a_write_longer_than_the_busy_timeout(self):
        gate, release = store._Gate(), threading.Event()
        held = threading.Event()

        def hold():
            with gate.write():
                held.set()
                release.wait(WAIT_SECONDS)

        def read():
            with gate.read_start():
                return "read"

        # A write turn may wait up to the busy timeout to begin and again to commit.
        with patch.object(store, "BUSY_TIMEOUT", 0.01), ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(hold)
            self.assertTrue(held.wait(WAIT_SECONDS))
            reader = pool.submit(read)
            self.until(lambda: gate.queued == 1)
            time.sleep(0.03)
            self.assertFalse(reader.done())
            release.set()
            running.result(timeout=WAIT_SECONDS)
            self.assertEqual(reader.result(timeout=WAIT_SECONDS), "read")

    def test_readers_arriving_while_a_writer_waits_go_after_it(self):
        gate, order = store._Gate(), []

        def write():
            with gate.write():
                order.append("write")

        def read():
            with gate.read_start():
                order.append("read")

        with ThreadPoolExecutor(max_workers=2) as pool:
            with gate.read_start():
                writer = pool.submit(write)
                self.until(lambda: gate.writers == 1)
                reader = pool.submit(read)
                self.until(lambda: gate.queued == 1)
                self.assertEqual(order, [])
            writer.result(timeout=WAIT_SECONDS)
            reader.result(timeout=WAIT_SECONDS)
        self.assertEqual(order, ["write", "read"])

    def until(self, predicate):
        deadline = time.monotonic() + WAIT_SECONDS
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.001)
