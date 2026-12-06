from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_bootstrap import OWNER, ServerFixture, connect


class ContentionTests(ServerFixture, unittest.TestCase):
    def test_go_http_contention_is_retryable_and_recovers(self):
        with TemporaryDirectory() as directory, ExitStack() as cleanup:
            path = Path(directory) / "http.sqlite3"
            server = self.start_server(path)
            cleanup.callback(self.stop_server, server)
            for mode in ("IMMEDIATE", "EXCLUSIVE"):
                with self.subTest(mode=mode), connect(path) as db:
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
