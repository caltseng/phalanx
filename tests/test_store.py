from contextlib import closing
from hashlib import sha256
from pathlib import Path
import runpy
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from phalanx.store import connect, initialize, write_transaction

from test_bootstrap import OWNER, ServerFixture, claim_stage

conversion = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "convert_store.py"))
convert, objects = conversion["convert"], conversion["objects"]


class SchemaTest(unittest.TestCase):
    def test_python_initialization_matches_go_schema(self):
        schema = Path(__file__).resolve().parents[1] / "server" / "internal" / "testdb" / "schema.sql"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "python.sqlite3"
            initialize(path)
            with connect(path) as python, closing(sqlite3.connect(":memory:")) as go:
                go.executescript(schema.read_text(encoding="utf-8"))
                query = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
                self.assertEqual([tuple(row) for row in python.execute(query)],
                                 go.execute(query).fetchall())
                for pragma in ("application_id", "user_version"):
                    self.assertEqual(python.execute(f"PRAGMA {pragma}").fetchone()[0],
                                     go.execute(f"PRAGMA {pragma}").fetchone()[0])


class StoreConversionTest(ServerFixture, unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.root / "source.sqlite3"
        initialize(self.source)
        server = self.start_server(self.source)
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/example/repo"})[0], 200)
        code, self.item = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Keep active work", "target": "report"})
        self.assertEqual(code, 201, self.item)
        code, self.closed = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Keep history", "target": "report"})
        self.assertEqual(code, 201, self.closed)
        code, closed = self.request(
            f"/v1/items/{self.closed['id']}/executions/{self.closed['execution']['id']}/cancel", OWNER,
            {"expected_version": 1, "reason": "Keep historical report"})
        self.assertEqual(code, 200, closed)
        self.wait_execution(self.closed["id"], "cancelled")
        self.token = "w" * 32
        self.claim = claim_stage(self, self.item["id"], self.token)
        self.stop_server(server)
        with write_transaction(self.source) as db:
            for table in ("issue_scout_decisions", "issue_sources", "issue_scout_passes", "issue_scout_settings"):
                db.execute(f"DROP TABLE {table}")
            for name in ("runner_id", "lease_digest", "blocker"):
                db.execute(f"ALTER TABLE attempts ADD COLUMN {name} TEXT NOT NULL DEFAULT 'retired'")
            db.execute("ALTER TABLE attempts ADD COLUMN lease_expires_at INTEGER NOT NULL DEFAULT 42")
            db.execute("CREATE TABLE attempt_workers (attempt_id TEXT PRIMARY KEY, reference TEXT NOT NULL)")
            db.execute("INSERT INTO attempt_workers VALUES (?, 'historical session')", (self.claim["attempt_id"],))
            db.execute("PRAGMA user_version=24")

    def test_conversion_matches_fresh_schema_preserves_records_and_resumes_active_writer(self):
        before = sha256(self.source.read_bytes()).digest()
        destination = self.root / "converted.sqlite3"
        result = convert(self.source, destination)
        self.assertTrue(result["sqlite_master_matches"])
        archive = result["source_archive"]
        self.assertEqual(archive["sha256"], before.hex())
        self.assertEqual(archive["path"], str(self.source.resolve()))
        self.assertEqual(archive["tables"]["attempt_workers"]["rows"], 1)
        self.assertIn("lease_digest", archive["tables"]["attempts"]["columns"])
        self.assertEqual(sha256(self.source.read_bytes()).digest(), before)
        fresh = self.root / "fresh.sqlite3"
        initialize(fresh)
        with connect(fresh) as new, connect(destination) as converted, connect(self.source) as old:
            self.assertEqual(objects(new), objects(converted))
            for table in ("executions", "transition_history", "reports", "writers",
                          "operator_progress", "operator_change"):
                self.assertEqual(list(map(tuple, old.execute(f"SELECT * FROM {table}"))),
                                 list(map(tuple, converted.execute(f"SELECT * FROM {table}"))))
        initialize(destination)
        self.start_server(destination)
        status, closed = self.get(f"/v1/items/{self.closed['id']}", OWNER)
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["execution"]["state"]["status"], "cancelled")
        status, report = self.get(closed["execution"]["state"]["final_output"]["reference"], OWNER)
        self.assertEqual(status, 200, report)
        self.assertIn("Keep historical report", report)
        status, board = self.get("/v1/operator/executions?kind=closed", OWNER)
        self.assertEqual(status, 200, board)
        self.assertIn(self.closed["execution"]["id"], {row["id"] for row in board["items"]})
        status, current = self.get("/v1/writer", self.token)
        self.assertEqual(status, 200, current)
        self.assertEqual(current["writer"]["attempt_id"], self.claim["attempt_id"])
        execution = current["id"]
        status, advanced = self.request(
            f"/v1/items/{self.item['id']}/executions/{execution}/result", self.token, {
                "expected_version": current["version"], "attempt_id": self.claim["attempt_id"],
                "stage": "report_drafting", "outcome": "succeeded", "report_markdown": "Preserved work.",
            })
        self.assertEqual(status, 200, advanced)
        self.assertEqual(advanced["state"]["stage"], "report_review")

    def test_conversion_refuses_unknown_columns_and_never_replaces_files(self):
        destination = self.root / "converted.sqlite3"
        with write_transaction(self.source) as db:
            db.execute("ALTER TABLE attempts ADD COLUMN unreviewed TEXT")
        with self.assertRaisesRegex(ValueError, "Unexpected columns"):
            convert(self.source, destination)
        self.assertFalse(destination.exists())
        destination.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            convert(self.source, destination)
        self.assertEqual(destination.read_bytes(), b"keep")

    def test_bootstrap_rejects_schema_24_without_changing_it(self):
        before = self.source.read_bytes()
        with self.assertRaisesRegex(ValueError, "offline conversion"):
            initialize(self.source)
        self.assertEqual(self.source.read_bytes(), before)

    def test_conversion_also_accepts_current_source_without_retired_metadata(self):
        with write_transaction(self.source) as db:
            db.execute("DROP TABLE attempt_workers")
            for name in ("runner_id", "lease_digest", "lease_expires_at", "blocker"):
                db.execute(f"ALTER TABLE attempts DROP COLUMN {name}")
        result = convert(self.source, self.root / "current.sqlite3")
        self.assertEqual(result["rows"]["attempts"], 1)
        self.assertTrue(result["sqlite_master_matches"])

    def test_schema_25_conversion_preserves_records_and_starts_scouting_disabled(self):
        with write_transaction(self.source) as db:
            db.execute("DROP TABLE attempt_workers")
            for name in ("runner_id", "lease_digest", "lease_expires_at", "blocker"):
                db.execute(f"ALTER TABLE attempts DROP COLUMN {name}")
            db.execute("PRAGMA user_version=25")
        destination = self.root / "schema26.sqlite3"
        result = convert(self.source, destination)
        self.assertEqual(result["source_archive"]["schema_version"], 25)
        self.assertFalse(result["scouting_enabled"])
        with connect(destination) as db:
            self.assertEqual(db.execute("SELECT enabled, revision FROM issue_scout_settings").fetchone()[:], (0, 0))
            self.assertEqual(db.execute("SELECT count(*) FROM writers").fetchone()[0], 1)
