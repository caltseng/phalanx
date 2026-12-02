import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from phalanx import store
from test_bootstrap import OWNER, ServerFixture


class RollbackTests(unittest.TestCase):
    def test_failed_commit_rolls_back_and_next_write_succeeds(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "commit.sqlite3"
            store.initialize(path)
            with store.connect(path, mode="ro") as reader:
                self.assertEqual(reader.execute("PRAGMA synchronous").fetchone()[0], 3)
                self.assertEqual(reader.execute("PRAGMA busy_timeout").fetchone()[0], 2000)
                reader.execute("BEGIN")
                original = reader.execute("SELECT max_writers FROM dispatch_settings").fetchone()[0]
                with patch.object(store, "BUSY_TIMEOUT", 0.05):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        with store.write_transaction(path) as db:
                            db.execute("UPDATE dispatch_settings SET max_writers=100")
                reader.execute("ROLLBACK")
            with store.write_transaction(path) as db:
                self.assertEqual(db.execute("SELECT max_writers FROM dispatch_settings").fetchone()[0],
                                 original)
                db.execute("UPDATE dispatch_settings SET max_writers=11")
            with store.connect(path, mode="ro") as db:
                self.assertEqual(db.execute("SELECT max_writers FROM dispatch_settings").fetchone()[0], 11)

    def test_canceled_transaction_rolls_back(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cancel.sqlite3"
            store.initialize(path)
            for error in (RuntimeError, asyncio.CancelledError):
                with self.subTest(error=error):
                    with store.connect(path, mode="ro") as db:
                        original = db.execute("SELECT * FROM dispatch_settings").fetchall()
                    with self.assertRaises(error):
                        with store.write_transaction(path) as db:
                            db.execute("UPDATE dispatch_settings SET max_writers=100")
                            raise error
                    with store.write_transaction(path) as db:
                        self.assertEqual(db.execute("SELECT * FROM dispatch_settings").fetchall(), original)


class ContentionTests(ServerFixture, unittest.TestCase):
    def test_go_http_contention_is_retryable_and_recovers(self):
        with TemporaryDirectory() as directory, ExitStack() as cleanup:
            path = Path(directory) / "http.sqlite3"
            server = self.start_server(path)
            cleanup.callback(self.stop_server, server)
            for mode in ("IMMEDIATE", "EXCLUSIVE"):
                with self.subTest(mode=mode), store.connect(path) as db:
                    before = self.get("/v1/dispatch/settings", OWNER)
                    db.execute(f"BEGIN {mode}")
                    try:
                        with ThreadPoolExecutor(max_workers=5) as pool:
                            pending = [pool.submit(self.request, "/v1/dispatch/settings", OWNER,
                                                   {"max_writers": 23}, method="PUT")
                                       for _ in range(4)]
                            self.assertEqual(pool.submit(self.get, "/v1/owner/status", OWNER).result(),
                                             (200, {"role": "owner"}))
                            for future in pending:
                                code, body = future.result()
                                self.assertEqual(code, 503, body)
                                self.assertIn("retry the same request", body["detail"])
                    finally:
                        db.execute("ROLLBACK")
                    self.assertEqual(self.get("/v1/dispatch/settings", OWNER), before)
                    self.assertEqual(self.request("/v1/dispatch/settings", OWNER,
                                                  {"max_writers": 23}, method="PUT")[0], 200)
            self.assertIsNone(server.poll())
