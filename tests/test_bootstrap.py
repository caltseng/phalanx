from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import socket
import signal
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from timing import WAIT_SECONDS


OWNER = "o" * 32
RUNNER = "r" * 32
SQLITE = Path(__file__).resolve().parents[1] / "server" / "internal" / "sqlite"


@contextmanager
def connect(path, *, mode="rw"):
    """Open a test-only SQLite connection to seed or inspect a Go server's store."""
    uri = f"{Path(path).resolve().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(uri, uri=True, timeout=2, autocommit=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        yield db


@contextmanager
def write_transaction(path):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.execute("COMMIT")


def initialize(path):
    """Create a new store like `phalanx-server initialize`, from its schema and seed rows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        with connect(path, mode="ro") as db:
            if db.execute("PRAGMA user_version").fetchone()[0]:
                return
    script = "".join((SQLITE / name).read_text(encoding="utf-8") for name in ("schema.sql", "seed.sql"))
    with connect(path, mode="rwc") as db:
        db.executescript(f"BEGIN;\n{script}\nCOMMIT;")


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

    def start_server(self, path, *, cleanup=None, **environment):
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
        (cleanup or self.addCleanup)(self.stop_server, server)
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
                timeout=REQUEST_TIMEOUT, raw=False, url=None, key=None):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if key:
            headers["Idempotency-Key"] = key
        data = None if body is None else json.dumps(body).encode("utf-8")
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = urlopen(Request((url or self.url) + path, data=data, headers=headers, method=method),
                               timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            if response.code == 401:
                self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
            if raw:
                return response.code, response.read()
            if response.headers.get_content_type() == "application/json":
                return response.code, json.load(response)
            return response.code, response.read().decode("utf-8")


class SharedServerFixture(ServerFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.path = Path(directory.name) / "queue.sqlite3"
        cls._empty_database = Path(directory.name) / "empty.sqlite3"
        initialize(cls._empty_database)
        cls._server_case = cls()
        cls._server_case.start_server(cls.path)

    def start_server(self, path, **environment):
        cls = type(self)
        server = ServerFixture.start_server(
            cls._server_case, path, cleanup=cls.addClassCleanup, **environment)
        cls.server, cls.url = server, cls._server_case.url
        cls._server_environment = environment
        self.url = cls.url
        return server

    def setUp(self):
        super().setUp()
        cls = type(self)
        self.assertIsNone(cls.server.poll(), "Shared Go fixture exited between tests")
        if cls._server_environment:
            self.stop_server(cls.server)
        # Backup overwrites the disposable store in place: pooled Go connections
        # must keep the same file, and SQLite invalidates their cached schema.
        with connect(cls._empty_database, mode="ro") as source, connect(cls.path) as target:
            source.backup(target)
        if cls.server.poll() is not None:
            self.start_server(cls.path)


class BootstrapTest(ServerFixture, unittest.TestCase):
    def test_raw_requests_preserve_json_receipts_and_auth_errors(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "raw.sqlite3")
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://example.test/repo"})[0], 200)
        body = {"repository_id": "repo", "goal": "Raw receipts", "target": "report"}
        accepted = self.request("/v1/items", OWNER, body, key="intake", raw=True, url=self.url)
        self.assertEqual(accepted[0], 201)
        self.assertIsInstance(accepted[1], bytes)
        self.assertEqual(self.request("/v1/items", OWNER, body, key="intake", raw=True), accepted)
        self.assertEqual(self.request("/v1/items", OWNER, body, key="intake"),
                         (201, json.loads(accepted[1])))
        self.assertEqual(self.request("/v1/owner/status", "invalid", raw=True)[0], 401)

    def test_shared_server_resets_data_and_schema_without_restarting(self):
        processes = []
        writer_token = "w" * 32

        class IsolationTest(SharedServerFixture, unittest.TestCase):
            def test_1_mutate(self):
                processes.append(self.server)
                self.assertEqual(self.request("/v1/repositories", OWNER, {
                    "id": "leak", "remote": "https://example.test/repo"})[0], 200)
                status, item = self.request("/v1/items", OWNER, {
                    "repository_id": "leak", "goal": "Writer must not survive reset"})
                self.assertEqual(status, 201, item)
                claim_stage(self, item["id"], writer_token)
                self.assertEqual(self.request(
                    "/v1/writer/attempt", writer_token, method="POST")[0], 200)
                self.assertEqual(self.request("/v1/dispatch/settings", OWNER,
                                              {"paused": True}, method="PUT")[0], 200)
                with connect(self.path) as db:
                    db.execute("ALTER TABLE work_items RENAME TO work_items_gone")

            def test_2_clean(self):
                self.assertIs(self.server, processes[0])
                self.assertIsNone(self.server.poll())
                self.assertEqual(self.request(
                    "/v1/writer/attempt", writer_token, method="POST")[0], 401,
                    "Go must not retain authenticated writer state after the SQLite restore")
                self.assertEqual(self.get("/v1/repositories", OWNER), (200, []))
                self.assertFalse(self.get("/v1/dispatch/settings", OWNER)[1]["paused"])
                self.assertEqual(self.request("/v1/repositories", OWNER, {
                    "id": "fresh", "remote": "https://example.test/repo"})[0], 200)
                self.assertEqual(self.request("/v1/items", OWNER, {
                    "repository_id": "fresh", "goal": "Uses restored schema"})[0], 201)

        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(IsolationTest).run(result)
        self.assertEqual(result.testsRun, 2)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertIsNotNone(processes[0].poll())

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
                    self.run_admin(path, "backup", saved)
                    self.run_admin(path, "backup", saved, success=False)
                    with connect(path) as db:
                        db.execute("INSERT INTO sample VALUES ('after snapshot')")
                finally:
                    self.stop_server(server)

            self.run_admin(restored, "restore", saved)
            self.run_admin(path, "restore", saved, success=False)
            for db_path, expected in ((path, ["durable", "after snapshot"]), (restored, ["durable"])):
                with self.subTest(path=db_path.name):
                    server = self.start_server(db_path)
                    try:
                        with connect(db_path) as db:
                            self.assertEqual([row[0] for row in db.execute("SELECT value FROM sample ORDER BY rowid")],
                                             expected)
                    finally:
                        self.stop_server(server)

    def run_admin(self, database, command, argument, *, success=True):
        env = {key: value for key, value in os.environ.items() if not key.startswith("PHALANX_")}
        result = subprocess.run(
            [str(Path(os.environ["PHALANX_TEST_SERVER"]).resolve(strict=True)), command, str(argument)],
            env={**env, "PHALANX_DB": str(database)}, capture_output=True, text=True, timeout=WAIT_SECONDS,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
