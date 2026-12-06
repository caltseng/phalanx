import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from fixtures import (
    OWNER, RUNNER, WAIT_SECONDS, ServerFixture, SharedServerFixture, claim_stage, connect,
)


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
