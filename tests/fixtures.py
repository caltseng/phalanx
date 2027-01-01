"""Shared test fixtures: Go HTTP servers, SQLite seeding, Git, writers and the CLI runner.

Test modules and probes import shared fixtures from here or sibling fixture modules,
never from another test module.
"""

from contextlib import chdir, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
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
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


# One generous deadline for tests that wait on threads, processes, loops, or local checks.
# Loaded hosts and CI runners can stall work for minutes, and correct code must not fail
# because of it. Waits return as soon as their condition holds, so this only bounds a hang.
WAIT_SECONDS = 300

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


def global_git_config(test, *settings):
    """Give the test its own global Git configuration holding the (key, value) settings."""
    temp = TemporaryDirectory(prefix="phalanx-git-home-")
    test.addCleanup(temp.cleanup)
    home = Path(temp.name)
    for key, value in settings:
        git(home, "config", "--file", str(home / ".gitconfig"), "--add", key, value)
    patcher = patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home)})
    patcher.start()
    test.addCleanup(patcher.stop)


def serve_origin_locally(test, remote, source):
    """Fetch a public remote from a local repository, which launch would otherwise refuse."""
    global_git_config(test, (f"url.{source}.insteadOf", remote))
    patcher = patch("phalanx.workspaces.WorkspaceManager.verify_origin_transport")
    patcher.start()
    test.addCleanup(patcher.stop)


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
    def wait_execution(self, item_id, status, *, retry_store_busy=False):
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            code, item = self.request(f"/v1/items/{item_id}", OWNER, retry_store_busy=retry_store_busy)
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
                 "--assets", str(Path(__file__).resolve().parents[1] / "server" / "assets")],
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
                timeout=REQUEST_TIMEOUT, raw=False, url=None, key=None, retry_store_busy=False):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if key:
            headers["Idempotency-Key"] = key
        data = None if body is None else json.dumps(body).encode("utf-8")
        if data is not None:
            headers["Content-Type"] = "application/json"
        retried = False
        while True:
            try:
                response = urlopen(Request((url or self.url) + path, data=data, headers=headers, method=method),
                                   timeout=timeout)
            except HTTPError as error:
                response = error
            with response:
                if response.code == 401:
                    self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
                content = response.read()
                if retry_store_busy and not retried and response.code == 503:
                    from phalanx.api_client import _store_busy_retry

                    detail = content.decode("utf-8", errors="replace")
                    if _store_busy_retry(response, detail):
                        print(f"Retrying {method or ('POST' if data is not None else 'GET')} after HTTP 503: "
                              f"{detail}", flush=True)
                        retried = True
                        time.sleep(1)
                        continue
                if raw:
                    return response.code, content
                if response.headers.get_content_type() == "application/json":
                    return response.code, json.loads(content)
                return response.code, content.decode("utf-8")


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
        deadline = time.monotonic() + WAIT_SECONDS

        def check_progress(status, remaining, total):
            # sqlite3.backup retries BUSY/LOCKED even after the connection timeout.
            if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
                self.fail(f"Timed out restoring {cls.path} (SQLite status {status})")

        with connect(cls._empty_database, mode="ro") as source, connect(cls.path) as target:
            source.backup(target, progress=check_progress)
        if cls.server.poll() is not None:
            self.start_server(cls.path)


class WriterFixture:
    def registration(self, row, token, **fields):
        return {"expected_version": row.get("execution", row)["version"],
                "captain_id": self.captain["id"], "runtime": "native",
                "nonce": token_urlsafe(16), "token_digest": digest(token), **fields}

    def submit(self, token, binding, **fields):
        body = {"attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
                "expected_version": binding["version"], "outcome": "succeeded", **fields}
        status, response = self.request(
            f"/v1/items/{binding['item_id']}/executions/{binding['id']}/result", token, body)
        self.assertEqual(status, 200, response)
        return response


def run_cli(arguments, *, env=None, cwd=None):
    """Invoke the real CLI without paying for a Python process per command."""
    from phalanx.__main__ import main

    argv = ["phalanx", *arguments]
    stdout, stderr = StringIO(), StringIO()
    returncode = 0
    with (patch("sys.argv", argv), patch.dict(os.environ, env or {}),
          chdir(cwd) if cwd is not None else nullcontext(),
          redirect_stdout(stdout), redirect_stderr(stderr)):
        try:
            main()
        except SystemExit as error:
            if error.code is None:
                returncode = 0
            elif isinstance(error.code, int):
                returncode = error.code
            else:
                print(error.code, file=stderr)
                returncode = 1
    return subprocess.CompletedProcess(argv, returncode, stdout.getvalue(), stderr.getvalue())
