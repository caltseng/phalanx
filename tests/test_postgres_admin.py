"""Synthetic offline conversion/current-data recovery through real native tools."""

import hashlib
import json
import os
from pathlib import Path
from secrets import token_hex, token_urlsafe
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from test_bootstrap import OWNER, RUNNER, ServerFixture, digest
from timing import WAIT_SECONDS


class PostgresOfflineAdminTest(ServerFixture, unittest.TestCase):
    def setUp(self):
        source = os.environ.get("PHALANX_TEST_POSTGRES_DSN")
        self.admin = os.environ.get("PHALANX_TEST_POSTGRES_ADMIN")
        self.psql = os.environ.get("PHALANX_TEST_PSQL")
        if not source or not self.admin or not self.psql or not os.environ.get("PHALANX_PG_BIN"):
            if os.environ.get("PHALANX_REQUIRE_POSTGRES_TESTS") == "1":
                self.fail("Explicit disposable PostgreSQL17/native binaries/tools are required")
            self.skipTest("Disposable offline PostgreSQL tooling not selected")
        parsed = urlsplit(source)
        self.assertIn(parsed.hostname, {"localhost", "127.0.0.1", "::1"})
        self.control = {
            key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
        self.control.update(
            PGHOST=parsed.hostname, PGPORT=str(parsed.port or 5432),
            PGUSER=unquote(parsed.username or ""), PGPASSWORD=unquote(parsed.password or ""),
            PGDATABASE=parsed.path.lstrip("/"),
            PGSSLMODE=parse_qs(parsed.query).get("sslmode", ["verify-full"])[0])
        self.databases = ["phalanx_pg04_" + token_hex(8) for _ in range(2)]
        for name in self.databases:
            self.sql(f'CREATE DATABASE "{name}" TEMPLATE template0 ENCODING \'UTF8\'')
            self.addCleanup(self.sql, f'DROP DATABASE "{name}" WITH (FORCE)')
        self.dsns = [urlunsplit(parsed._replace(path="/" + name)) for name in self.databases]
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def sql(self, statement):
        result = subprocess.run(
            [self.psql, "-X", "-q", "-v", "ON_ERROR_STOP=1"], input=statement,
            text=True, capture_output=True, env=self.control, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, "Synthetic PostgreSQL control statement failed")

    def wire(self, route, body=None, *, token=OWNER, key=None, method=None):
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        request = Request(self.url + route, headers=headers, method=method,
                          data=None if body is None else json.dumps(body).encode())
        try:
            response = urlopen(request, timeout=WAIT_SECONDS)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.read()

    def call(self, route, body=None, **options):
        status, response = self.wire(route, body, **options)
        self.assertIn(status, (200, 201), response)
        return json.loads(response)

    def admin_command(self, command, path, index=0):
        env = {key: value for key, value in os.environ.items() if not key.startswith("PHALANX_")}
        env.update(
            PHALANX_STORAGE="postgres", PHALANX_POSTGRES_DSN=self.dsns[index],
            PHALANX_POSTGRES_ADMIN=self.admin,
            PHALANX_POSTGRES_ADMIN_SHA256=hashlib.sha256(Path(self.admin).read_bytes()).hexdigest(),
            PHALANX_PG_BIN=os.environ["PHALANX_PG_BIN"])
        completed = subprocess.run(
            [sys.executable, "-m", "phalanx", "server", command, str(path)],
            env=env, capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertNotIn(self.databases[index], completed.stdout)
        self.assertNotIn(self.dsns[index], completed.stdout)
        return result

    def start_postgres(self, index):
        return self.start_server(
            self.root / f"unused-{index}.sqlite3", PHALANX_DB="",
            PHALANX_STORAGE="postgres", PHALANX_POSTGRES_DSN=self.dsns[index])

    def comparable(self, value):
        if isinstance(value, dict):
            return {key: self.comparable(body) for key, body in value.items()
                    if key not in {"active_age_seconds", "wait_age_seconds"}}
        if isinstance(value, list):
            return [self.comparable(body) for body in value]
        return value

    def test_http_receipts_original_sqlite_and_evolved_postgres_restore(self):
        source = self.root / "source.sqlite3"
        local = self.start_server(source, PHALANX_STORAGE="sqlite")
        self.call("/v1/repositories", {"id": "repo", "remote": "https://github.com/example/synthetic.git"})
        payload = {"repository_id": "repo", "goal": "PG04 \u0000🚀", "target": "report"}
        intake = self.wire("/v1/items", payload, key="original-intake")
        self.assertEqual(intake[0], 201)
        item = json.loads(intake[1])
        captain = self.call("/v1/captains", {
            "session_ref": "synthetic-pg04", "charter_revision": "synthetic",
            "pickup": {"repositories": {"repo": None}}})
        token = token_urlsafe(32)
        route = f"/v1/items/{item['id']}/executions/{item['execution']['id']}"
        binding = self.call(route + "/writer", {
            "expected_version": 1, "captain_id": captain["id"],
            "runtime": "synthetic", "nonce": token_urlsafe(16), "token_digest": digest(token)},
            token=RUNNER)
        binding = self.call(route + "/writer", {
            "captain_id": captain["id"], "writer_id": binding["writer"]["id"],
            "session_id": "synthetic-pg04-writer"}, token=RUNNER, method="PATCH")
        question = {
            "attempt_id": binding["writer"]["attempt_id"], "stage": "report_drafting",
            "expected_version": binding["version"], "outcome": "needs_input",
            "question": {"prompt": "Synthetic question \u0000🚀", "handoff": "Disposable test"}}
        question_bytes = self.wire(route + "/result", question, token=token, key="question")
        self.assertEqual(question_bytes[0], 200)
        asked = json.loads(question_bytes[1])
        reply = {"expected_version": asked["version"], "answer": "Synthetic reply \u0000🚀"}
        reply_bytes = self.wire(route + "/reply", reply, key="reply")
        self.assertEqual(reply_bytes[0], 200)
        binding = self.call("/v1/writer/attempt", token=token, method="POST")
        markdown = "# Synthetic report \u0000🚀\n"
        draft = {
            "attempt_id": binding["writer"]["attempt_id"], "stage": "report_drafting",
            "expected_version": binding["version"], "outcome": "succeeded", "report_markdown": markdown}
        draft_bytes = self.wire(route + "/result", draft, token=token, key="draft")
        self.assertEqual(draft_bytes[0], 200)
        binding = json.loads(draft_bytes[1])
        endpoints = [
            "/health", "/v1/repositories", f"/v1/items/{item['id']}", route + "/timeline",
            "/v1/dispatch/settings", "/v1/operator/executions?limit=10"]
        expected = {endpoint: self.call(endpoint) for endpoint in endpoints}
        self.stop_server(local)
        original_digest = hashlib.sha256(source.read_bytes()).hexdigest()
        manifest = self.admin_command("import-sqlite", source)
        self.assertTrue(manifest["verified"])
        self.assertEqual(manifest["tables"], manifest["target_tables"])
        self.assertEqual(len(manifest["tables"]), 30)
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), original_digest)
        pg = self.start_postgres(0)
        for endpoint in endpoints:
            self.assertEqual(self.comparable(self.call(endpoint)),
                             self.comparable(expected[endpoint]), endpoint)
        self.assertEqual(self.wire("/v1/items", payload, key="original-intake"), intake)
        self.assertEqual(self.wire(route + "/result", question, token=token, key="question"), question_bytes)
        self.assertEqual(self.wire(route + "/reply", reply, key="reply"), reply_bytes)
        self.assertEqual(self.wire(route + "/result", draft, token=token, key="draft"), draft_bytes)
        review = {
            "attempt_id": binding["writer"]["attempt_id"], "stage": "report_review",
            "expected_version": binding["version"], "outcome": "succeeded",
            "report_revision": digest(markdown)}
        binding = self.call(route + "/result", review, token=token, key="later-review")
        final = {**review, "attempt_id": binding["writer"]["attempt_id"], "stage": "report_storage",
                 "expected_version": binding["version"]}
        self.call(route + "/result", final, token=token, key="later-finalization")
        self.wait_execution(item["id"], "completed")
        self.assertEqual(self.wire(route + "/report"), (200, markdown.encode()))
        advanced = self.call(f"/v1/items/{item['id']}")
        self.stop_server(pg)
        backup = self.root / "current-data-backup"
        saved = self.admin_command("backup", backup)
        restored = self.admin_command("restore", backup, 1)
        self.assertEqual(saved, restored)
        current = self.start_postgres(1)
        self.assertEqual(self.call(f"/v1/items/{item['id']}"), advanced)
        self.assertEqual(self.wire(route + "/report"), (200, markdown.encode()))
        self.assertEqual(self.wire("/v1/items", payload, key="original-intake"), intake)
        self.stop_server(current)
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), original_digest)
        original = self.start_server(source, PHALANX_STORAGE="sqlite")
        self.assertEqual(self.call(f"/v1/items/{item['id']}"), expected[f"/v1/items/{item['id']}"])
        self.assertEqual(self.wire(route + "/result", draft, token=token, key="draft"), draft_bytes)
        self.assertEqual(self.wire(route + "/report")[0], 404)
        self.stop_server(original)
        # A normal SQLite runtime reopen may update physical header/journal
        # bookkeeping. Its complete schema/row/order fingerprint must not change.
        self.assertEqual(self.admin_command("import-sqlite", source), manifest)
        evidence = os.environ.get("PHALANX_TEST_POSTGRES_EVIDENCE")
        if evidence:
            destination = Path(evidence)
            self.assertTrue(destination.is_absolute())
            destination.mkdir(mode=0o700, parents=True, exist_ok=False)
            with (destination / "pg04-http-recovery.json").open("x", encoding="utf-8") as output:
                json.dump({
                    "test": self.id(), "passed": True, "import": manifest, "backup": saved,
                    "original_sqlite_sha256_unchanged_through_conversion": original_digest,
                    "original_sqlite_logical_fingerprint_unchanged_after_reopen": manifest["source_fingerprint"],
                    "exact_receipt_sha256": {
                        "intake": hashlib.sha256(intake[1]).hexdigest(),
                        "question": hashlib.sha256(question_bytes[1]).hexdigest(),
                        "reply": hashlib.sha256(reply_bytes[1]).hexdigest(),
                        "draft": hashlib.sha256(draft_bytes[1]).hexdigest()},
                    "post_import_report_survived_postgres_restore": True,
                    "post_import_report_absent_from_original_sqlite": True,
                }, output, indent=2, sort_keys=True)
