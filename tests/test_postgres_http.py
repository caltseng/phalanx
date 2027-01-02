"""Conversion-preview acceptance against an explicitly supplied disposable PG17.

No client database adapter: application operations use the real Go HTTP process
and the unchanged Python APIClient. psql only provisions/inspects synthetic test
fixtures. Never select a live database for PHALANX_TEST_POSTGRES_DSN.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from dataclasses import replace
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import subprocess
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from phalanx import shift
from phalanx.api_client import APIClient
from phalanx.reconciler import Reconciler
from phalanx.transitions import item_branch
from fixtures import OWNER, RUNNER, WAIT_SECONDS, WriterFixture, digest, git, run_cli, serve_origin_locally
from postgres_fixture import PostgresFixture
from postgres_faults import CommitAckProxy
from reconciler_fixtures import FakeGitHub, pull_request


RACE_LOCK = 0x504709
WRITE_LOCK = 0x50484C5800000002


class PostgresHTTPFixture(WriterFixture, PostgresFixture):
    def setUp(self):
        super().setUp()
        self.evidence = {}
        env = {key: value for key, value in os.environ.items() if not key.startswith("PHALANX_")}
        env.update(PHALANX_STORAGE="postgres", PHALANX_POSTGRES_DSN=self.dsn)
        completed = subprocess.run([self.admin, "initialize"], env=env, capture_output=True,
                                   timeout=WAIT_SECONDS)
        self.assertEqual(completed.returncode, 0, "Native disposable PostgreSQL initialize failed")
        self.start_pair()
        self.clients = [APIClient(url, OWNER, timeout=WAIT_SECONDS) for url in self.urls]
        self.clients[0].call("/v1/repositories", {"id": "repo", "remote": "https://github.com/e/r.git"})
        self.captain = self.clients[0].call("/v1/captains", {
            "session_ref": "pg03-synthetic", "charter_revision": "test",
            "pickup": {"repositories": {"repo": None}}})

    def start_pair(self, dsn=None):
        self.servers, self.urls = [], []
        for number in range(2):
            path = self.root / f"process-{number}.unused"
            path.touch()  # Bypass the shared launcher's SQLite initialization, not PostgreSQL storage.
            server = self.start_server(
                path, PHALANX_DB="",
                PHALANX_STORAGE="postgres", PHALANX_POSTGRES_DSN=dsn or self.dsn,
                PHALANX_PG_MAX_CONNECTIONS="8")
            self.servers.append(server)
            self.urls.append(self.url)
        self.url = self.urls[0]

    def wire(self, process, route, body=None, *, token=OWNER, method=None, key=None):
        return self.request(route, token, body, method=method, key=key,
                            raw=True, url=self.urls[process])

    def race(self, route, bodies, *, controlled=False, **options):
        return self.race_calls([(index, route, body, options) for index, body in enumerate(bodies)],
                               controlled=controlled)

    def race_calls(self, calls, *, controlled=False):
        barrier = threading.Barrier(len(calls))

        def call(arguments):
            barrier.wait(timeout=WAIT_SECONDS)
            index, route, body, options = arguments
            return self.wire(index, route, body, **options)

        with ThreadPoolExecutor(max_workers=2) as pool:
            if controlled:
                self.assert_race_quiescence()
                with self.sql_lock(RACE_LOCK):
                    futures = [pool.submit(call, arguments) for arguments in calls]

                    def blocked():
                        counts = self.sql(f"""SELECT
                            count(*) FILTER (WHERE classid=0 AND objid={RACE_LOCK}),
                            count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted
                            AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                            AND ((classid=0 AND objid={RACE_LOCK})
                                 OR (classid={WRITE_LOCK >> 32} AND objid={WRITE_LOCK & 0xffffffff}))""")
                        if all(future.done() for future in futures):
                            self.fail("Both mutations completed before the SQL race barrier")
                        return [int(value) for value in counts.split("|")]

                    self.until(blocked, lambda counts: counts[0] >= 1 and counts[1] >= 2,
                               "Both production requests did not reach transaction contention")
            else:
                futures = [pool.submit(call, arguments) for arguments in calls]
            return [future.result() for future in futures]

    def assert_race_quiescence(self):
        self.assertEqual(self.sql("""SELECT
            (SELECT count(*) FROM phalanx.report_finalizations) +
            (SELECT count(*) FROM phalanx.dependency_refresh_jobs) +
            (SELECT count(*) FROM phalanx.dependency_audit WHERE cursor IS NOT NULL) +
            (SELECT count(*) FROM phalanx.work_dependencies)"""), "0",
            "Controlled races require no background-write sources")

    def restart_quiescent_pair(self):
        for server in self.servers:
            self.stop_server(server)
        self.assert_race_quiescence()
        # Stopping/draining both processes also excludes a previously cached
        # finalization intent whose durable row has already been removed.
        self.start_pair()
        self.clients = [APIClient(url, OWNER, timeout=WAIT_SECONDS) for url in self.urls]
        self.assert_race_quiescence()

    def until(self, read, predicate, message):
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            value = read()
            if predicate(value):
                return value
            self.assertLess(time.monotonic(), deadline, message)
            time.sleep(0.02)

    @contextmanager
    def sql_lock(self, key):
        env = dict(self.control_environment, PGDATABASE=self.database)
        process = subprocess.Popen(
            [self.psql, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env)
        try:
            process.stdin.write(f"SELECT pg_advisory_lock({key});\nSELECT 'ready';\n")
            process.stdin.flush()
            self.until(lambda: self.sql(
                f"SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted "
                f"AND classid={key >> 32} AND objid={key & 0xffffffff}"),
                lambda value: int(value) > 0, "Harness SQL lock was not acquired")
            yield
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=15)
                raise
            process.stdout.close()
            process.stderr.close()
            self.assertEqual(process.returncode, 0, "Harness SQL lock cleanup failed")

    def item(self, goal, **fields):
        return self.clients[0].call("/v1/items", {
            "repository_id": "repo", "goal": goal, "target": "report", **fields})

    @staticmethod
    def route(row):
        execution = row.get("execution", row)
        return f"/v1/items/{row.get('item_id', row['id'])}/executions/{execution['id']}"

    def kill_pair(self):
        for server in self.servers:
            if server.poll() is None:
                server.kill()
                server.wait(timeout=15)


class PostgresHTTPTest(PostgresHTTPFixture, unittest.TestCase):
    def test_scoped_captain_activity_revives_a_stale_postgres_registration(self):
        native_id = "01234567-abcd-4567-89ab-0123456789ab"
        prefix = "ghapp://sessions/"
        captain = self.clients[0].call("/v1/captains", {
            "session_ref": prefix + native_id, "charter_revision": "test",
            "pickup": {"repositories": {"repo": None}},
        })
        path = f"/v1/captains/{captain['id']}"
        wake = self.clients[0].call(path, {
            "state": "active", "charter_revision": "test", "wake_count": 1,
        }, method="PUT")
        self.sql("UPDATE phalanx.captains SET heartbeat_at=phalanx.bytes('2000-01-01T00:00:00+00:00') "
                 f"WHERE id=phalanx.bytes('{captain['id']}')")
        self.assertTrue(self.clients[1].call(path)["stale"])
        attributed = APIClient(self.urls[0], RUNNER, captain_session=prefix + native_id.upper())
        attributed.call(path)
        refreshed = self.clients[1].call(path)
        self.assertTrue(refreshed["live"])
        self.assertEqual(refreshed["wake_at"], wake["heartbeat_at"])

    def test_owner_handoff_moves_a_writer_and_fences_the_source(self):
        destination = self.clients[0].call("/v1/captains", {
            "session_ref": "handoff-destination", "charter_revision": "test",
            "pickup": {"repositories": {"repo": None}}})["id"]
        row, queued = self.item("Handed over"), self.item("Queued")
        binding = self.clients[0].call(self.route(row) + "/writer", {
            "expected_version": row["execution"]["version"], "captain_id": self.captain["id"], "runtime": "test",
            "nonce": "handoff-writer-nonce", "token_digest": digest("handoff-writer-token")})
        body = {"destination_captain_id": destination, "item_ids": [row["id"], queued["id"]]}
        receipt = self.clients[0].call("/v1/handoffs", body, key="postgres-handoff")
        self.assertEqual(self.clients[1].call("/v1/handoffs", body, key="postgres-handoff"), receipt)
        observed = self.clients[1].call(f"/v1/operator/items/{row['id']}")["item"]
        self.assertEqual(observed["writer"]["captain_id"], destination)
        self.assertEqual(observed["handoff"]["source_captain_id"], self.captain["id"])
        pickup = self.clients[1].call(f"/v1/operator/items/{queued['id']}")["item"]["pickup"]
        self.assertEqual(pickup["captain_ids"], [destination])
        with self.assertRaisesRegex(ValueError, "only that Captain acts on it while live"):
            self.clients[1].call(self.route(row) + "/writer/withdraw", {
                "captain_id": self.captain["id"], "writer_id": binding["writer"]["id"], "reason": "mine"})
        whole = self.clients[1].call("/v1/handoffs", {
            "source_captain_id": destination, "destination_captain_id": self.captain["id"]}, key="postgres-shift")
        self.assertCountEqual([item["item_id"] for item in whole["items"]], [row["id"], queued["id"]])

    def test_handed_over_writer_is_replaced_after_its_stop_is_recorded(self):
        destination = self.clients[0].call("/v1/captains", {
            "session_ref": "replacement-destination", "charter_revision": "test",
            "pickup": {"repositories": {"repo": None}}})["id"]
        row = self.item("Replaced after handoff")
        route = self.route(row) + "/writer"
        inherited = self.clients[0].call(route, {
            "expected_version": row["execution"]["version"], "captain_id": self.captain["id"], "runtime": "test",
            "nonce": "inherited-writer-nonce", "token_digest": digest("inherited-writer-token")})["writer"]["id"]
        update = {"captain_id": self.captain["id"], "writer_id": inherited}
        version = self.clients[0].call(route, {**update, "session_id": "inherited-session"}, method="PATCH")["version"]
        self.clients[0].call("/v1/handoffs", {"destination_captain_id": destination, "item_ids": [row["id"]]},
                             key="postgres-replacement")
        replacement = {"expected_version": version, "captain_id": destination, "runtime": "test",
                       "nonce": "replacement-writer-nonce", "token_digest": digest("replacement-writer-token"),
                       "replaces": inherited, "replaced_stopped": True}
        with self.assertRaisesRegex(ValueError, "handed over while busy"):
            self.clients[1].call(route, replacement)
        # The Captain that launched the writer may still report its stop.
        self.clients[1].call(route, {**update, "state": "stopped"}, method="PATCH")
        writer = self.clients[0].call(route, replacement)["writer"]
        self.assertEqual((writer["replaced_id"], writer["captain_id"]), (inherited, destination))
        observed = self.clients[1].call(f"/v1/operator/items/{row['id']}")["item"]["writer"]
        self.assertEqual((observed["id"], observed["captain_id"]), (writer["id"], destination))

    def test_decoded_nul_is_rejected_without_writing(self):
        for field in ({"goal": "before\u0000after"}, {"extra": [{"key\u0000": "value"}]}):
            payload = {"repository_id": "repo", "goal": "Valid", **field}
            status, response = self.wire(0, "/v1/items", payload, key="nul")
            self.assertEqual(status, 422, response)
            self.assertIn(b"U+0000", response)
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "0")

    def test_kill_before_commit_and_reconcile_original_key(self):
        key = 0x504706
        self.sql(f"""CREATE FUNCTION phalanx.pg06_before_commit() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN PERFORM pg_advisory_xact_lock({key}); RETURN NEW; END $$;
            CREATE TRIGGER pg06_before_commit BEFORE INSERT ON phalanx.request_receipts
            FOR EACH ROW EXECUTE FUNCTION phalanx.pg06_before_commit();""")
        payload = {"repository_id": "repo", "goal": "Killed before receipt commit", "target": "report"}
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.sql_lock(key):
                pending = pool.submit(self.wire, 0, "/v1/items", payload, key="before-commit")
                self.until(lambda: self.sql(
                    f"SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted AND objid={key}"),
                    lambda value: value == "1", "Receipt transaction did not reach precommit barrier")
                self.servers[0].kill()
                self.servers[0].wait(timeout=15)
                from urllib.error import URLError
                from http.client import RemoteDisconnected
                with self.assertRaises((URLError, RemoteDisconnected, ConnectionError)):
                    pending.result()
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "0")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.request_receipts "
                                  "WHERE scope=phalanx.bytes('intake')"), "0")
        self.sql("""DROP TRIGGER pg06_before_commit ON phalanx.request_receipts;
                    DROP FUNCTION phalanx.pg06_before_commit();""")
        self.stop_server(self.servers[1])
        self.start_pair()
        accepted = self.race("/v1/items", [payload, payload], key="before-commit")
        self.assertEqual([code for code, _ in accepted], [201, 201])
        self.assertEqual(accepted[0][1], accepted[1][1])
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "1")

    def test_real_commit_ack_loss_is_unknown_and_original_key_reconciles(self):
        for server in self.servers:
            self.stop_server(server)
        parsed = urlsplit(self.dsn)
        proxy = CommitAckProxy(parsed.port)
        self.evidence["wire_disconnects"] = proxy.disconnects
        self.addCleanup(proxy.close)
        dsn = urlunsplit(parsed._replace(
            netloc=f"{parsed.username}:{parsed.password}@127.0.0.1:{proxy.port}"))
        self.start_pair(dsn)
        payload = {"repository_id": "repo", "goal": "COMMIT reply deliberately lost", "target": "report"}
        proxy.armed.set()
        status, response = self.wire(0, "/v1/items", payload, key="lost-commit-ack")
        self.assertTrue(proxy.dropped.wait(timeout=5), "Real PostgreSQL COMMIT acknowledgement was not intercepted")
        self.assertGreaterEqual(status, 500, response)
        self.assertIn("commit outcome unknown",
                      (self.root / "process-0.log").read_text(encoding="utf-8").lower())
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "1")
        stored = self.sql("SELECT encode(convert_to(response_json,'UTF8'),'hex') FROM phalanx.request_receipts "
                          "WHERE idempotency_key=phalanx.bytes('lost-commit-ack')")
        # A second transaction is frozen at the actual COMMIT tag, before
        # PostgreSQL acknowledges it or the Go process can send any HTTP response.
        proxy.target = b"kill-after-commit"
        proxy.committed.clear()
        proxy.hold.set()
        proxy.armed.set()
        second = {**payload, "goal": "Kill after COMMIT before any HTTP response"}
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.wire, 0, "/v1/items", second, key="kill-after-commit")
            self.assertTrue(proxy.committed.wait(timeout=WAIT_SECONDS), "Post-COMMIT barrier not reached")
            self.assertFalse(pending.done(), "HTTP responded before post-COMMIT kill barrier")
            self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "2")
            from urllib.error import URLError
            from http.client import RemoteDisconnected
            proxy.expected_disconnects.set()
            self.servers[0].kill()
            self.servers[0].wait(timeout=15)
            proxy.release.set()
            with self.assertRaises((URLError, RemoteDisconnected, ConnectionError)):
                pending.result()
        self.kill_pair()
        self.start_pair()
        replay = self.race("/v1/items", [payload, payload], key="lost-commit-ack")
        self.assertEqual([code for code, _ in replay], [201, 201])
        self.assertEqual(replay[0][1].hex(), stored)
        self.assertEqual(replay[0][1], replay[1][1])
        self.assertEqual(self.wire(1, "/v1/items", second, key="kill-after-commit")[0], 201)
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "2")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.transition_history"), "2")

    def test_postgres_restart_preserves_receipts_and_recovers_both_pools(self):
        data = os.environ.get("PHALANX_TEST_POSTGRES_DATA")
        owner = os.environ.get("PHALANX_TEST_POSTGRES_OWNER")
        control = os.environ.get("PHALANX_TEST_PG_CTL")
        if not data or not owner or not control:
            self.fail("PostgreSQL restart requires the acceptance harness-owned cluster")
        root = Path(data).resolve(strict=True)
        self.assertEqual((root / "phalanx-test-owner").read_text(encoding="ascii"), owner)
        payload = {"repository_id": "repo", "goal": "Database restart receipt", "target": "report"}
        accepted = self.wire(0, "/v1/items", payload, key="database-restart")
        self.assertEqual(accepted[0], 201)
        with (root.parent / "restart-control.log").open("w") as log:
            result = subprocess.run([control, "-D", str(root), "-l", str(root.parent / "postgres.log"),
                                     "-m", "immediate", "-w", "restart"],
                                    stdout=log, stderr=subprocess.STDOUT, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, "Harness-owned PostgreSQL restart failed")
        self.evidence["restart_reconciliation_statuses"] = []

        def reconcile():
            responses = self.race("/v1/items", [payload, payload], key="database-restart")
            self.evidence["restart_reconciliation_statuses"].append([code for code, _ in responses])
            self.assertTrue(all(code in {201, 500, 503} for code, _ in responses), responses)
            self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "1")
            self.assertEqual(self.sql("SELECT count(*) FROM phalanx.transition_history"), "1")
            self.assertEqual(self.sql("SELECT encode(convert_to(response_json,'UTF8'),'hex') FROM phalanx.request_receipts "
                "WHERE idempotency_key=phalanx.bytes('database-restart')"), accepted[1].hex())
            return responses

        # Idle sockets can discover shutdown on their next use. Reconcile both
        # pools with the original key, never treating a transient 5xx as success.
        replay = self.until(reconcile, lambda responses: all(code == 201 for code, _ in responses),
                            "Both pools failed original-key reconciliation after PostgreSQL restart")
        self.assertEqual(replay[0][1], accepted[1])
        self.assertEqual(replay[1][1], accepted[1])
        for index in range(2):
            self.until(lambda: self.wire(index, "/health"), lambda response: response[0] == 200,
                       "Runtime health did not recover after original-key reconciliation")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "1")
        self.assertLessEqual(int(self.sql(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND application_name='phalanx-server'")), 16)

    def test_saturated_process_pools_timeout_and_recover_without_overconnection(self):
        key = WRITE_LOCK
        barrier = threading.Barrier(24)

        def request(index):
            barrier.wait(timeout=WAIT_SECONDS)
            return self.wire(index % 2, "/v1/items", {
                "repository_id": "repo", "goal": f"Pool request {index}", "target": "report"},
                key=f"pool-{index}")

        with ThreadPoolExecutor(max_workers=24) as pool:
            with self.sql_lock(key):
                requests = [pool.submit(request, index) for index in range(24)]
                physical = int(self.until(lambda: self.sql(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                    "AND application_name='phalanx-server'"), lambda value: int(value) == 16,
                    "Both eight-connection physical pools did not saturate"))
                self.assertEqual(physical, 16)
                self.evidence["physical_runtime_connections_peak"] = physical
                total = int(self.sql("SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend'"))
                maximum = int(self.sql("SHOW max_connections"))
                self.assertLessEqual(total, 18)
                self.assertGreaterEqual(maximum, total + 6)
                self.evidence.update(physical_cluster_connections=total, database_max_connections=maximum)
                self.until(lambda: sum(future.done() for future in requests),
                           lambda value: value > 0, "Saturated requests did not time out")
            responses = [future.result() for future in requests]
        self.assertIn(503, [code for code, _ in responses], responses)
        self.assertTrue(all(code in {201, 503} for code, _ in responses), responses)
        for index in range(24):
            # A timeout has no accepted receipt; a committed request replays its
            # original receipt. Neither path requires a new idempotency key.
            response = self.wire(index % 2, "/v1/items", {
                "repository_id": "repo", "goal": f"Pool request {index}", "target": "report"},
                key=f"pool-{index}")
            self.assertEqual(response[0], 201, response)
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "24")
        self.assertLessEqual(int(self.sql(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND application_name='phalanx-server'")), 16)
        self.assertEqual(self.wire(0, "/health")[0], 200)
        self.assertEqual(self.wire(1, "/health")[0], 200)

    def test_kill_finalization_backoff_and_mid_refresh_resume_without_http_traffic(self):
        item = self.item("Durable finalization and dependency fanout")
        token = token_urlsafe(32)
        binding = self.clients[0].call(self.route(item) + "/writer", self.registration(item, token))
        dependents = [self.item(f"Dependent {i}", dependencies=[
            {"upstream_id": item["id"], "milestone": "report"}]) for i in range(67)]
        markdown = "# Recovery 🚀\n"
        binding = self.submit(token, binding, report_markdown=markdown)
        binding = self.submit(token, binding, report_revision=digest(markdown))
        intent_key = 0x504708
        self.sql(f"""CREATE FUNCTION phalanx.pg06_fail_finalize() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN PERFORM pg_advisory_xact_lock({intent_key}); RETURN OLD; END $$;
            CREATE TRIGGER pg06_fail_finalize BEFORE DELETE ON phalanx.report_finalizations
            FOR EACH ROW EXECUTE FUNCTION phalanx.pg06_fail_finalize();""")
        final = {"attempt_id": binding["writer"]["attempt_id"], "stage": "report_storage",
                 "expected_version": binding["version"], "outcome": "succeeded",
                 "report_revision": digest(markdown)}
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.sql_lock(intent_key):
                pending = pool.submit(self.wire, 0, self.route(item) + "/result", final,
                                      token=token, key="durable-intent")
                self.until(lambda: self.sql(
                    f"SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted AND objid={intent_key}"),
                    lambda value: int(value) > 0, "Phase two did not reach its post-intent kill barrier")
                self.assertEqual(self.sql("SELECT count(*) FROM phalanx.request_receipts "
                    "WHERE idempotency_key=phalanx.bytes('durable-intent')"), "1")
                self.kill_pair()
                from urllib.error import URLError
                from http.client import RemoteDisconnected
                with self.assertRaises((URLError, RemoteDisconnected, ConnectionError)):
                    pending.result()
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.reports"), "0")
        self.sql("""CREATE OR REPLACE FUNCTION phalanx.pg06_fail_finalize() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN RAISE EXCEPTION 'synthetic savepoint failure' USING ERRCODE='23514'; END $$;""")
        self.start_pair()
        failures = self.until(lambda: self.sql("SELECT failures FROM phalanx.report_finalizations"),
                              lambda value: int(value) > 0, "Idle savepoint failure did not persist backoff")
        receipt = self.sql("SELECT encode(convert_to(response_json,'UTF8'),'hex') FROM phalanx.request_receipts "
                           "WHERE idempotency_key=phalanx.bytes('durable-intent')")
        self.kill_pair()
        persisted = self.sql("SELECT failures FROM phalanx.report_finalizations")
        self.assertGreaterEqual(int(persisted), int(failures))
        failures = persisted
        # Pin backoff in the future, then show receipt replay cannot rerun phase two.
        self.sql("UPDATE phalanx.report_finalizations SET due_at=9223372036854775807")
        self.start_pair()
        replay = self.wire(1, self.route(item) + "/result", final, token=token, key="durable-intent")
        self.assertEqual((replay[0], replay[1].hex()), (200, receipt))
        self.assertEqual(self.sql("SELECT failures FROM phalanx.report_finalizations"), failures)
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.reports"), "0")
        self.kill_pair()
        self.sql("""DROP TRIGGER pg06_fail_finalize ON phalanx.report_finalizations;
                    DROP FUNCTION phalanx.pg06_fail_finalize();""")
        self.start_pair()
        self.until(lambda: self.sql("SELECT count(*) FROM phalanx.dependency_refresh_jobs"),
                   lambda value: value == "0", "Pre-finalization refresh jobs did not drain")
        # Pause a later refresh batch after a committed cursor. The barrier is
        # SQL-only; there are no HTTP reads to drive either background worker.
        key = 0x504707
        self.sql(f"""CREATE FUNCTION phalanx.pg06_refresh_gate() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN
                IF EXISTS (SELECT 1 FROM phalanx.dependency_refresh_jobs j
                           JOIN phalanx.executions e ON e.item_id=j.upstream_id
                           WHERE j.cursor IS NOT NULL AND j.cursor<>phalanx.bytes('')
                           AND e.status=phalanx.bytes('completed')) THEN
                    PERFORM pg_advisory_xact_lock({key});
                END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER pg06_refresh_gate BEFORE UPDATE OF dependency_wait_json ON phalanx.executions
            FOR EACH ROW EXECUTE FUNCTION phalanx.pg06_refresh_gate();""")
        with self.sql_lock(key):
            self.sql("UPDATE phalanx.report_finalizations SET due_at=0")
            self.until(lambda: self.sql("SELECT count(*) FROM phalanx.reports"),
                       lambda value: value == "1", "Idle finalization did not complete")
            cursor = self.until(lambda: self.sql(
                "SELECT coalesce(encode(cursor,'hex'),'') FROM phalanx.dependency_refresh_jobs"),
                bool, "No committed refresh cursor before next batch")
            self.until(lambda: self.sql(
                f"SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted AND objid={key}"),
                lambda value: int(value) > 0, "Refresh did not reach the mid-batch kill barrier")
            self.kill_pair()
        self.assertEqual(self.sql(
            "SELECT encode(cursor,'hex') FROM phalanx.dependency_refresh_jobs"), cursor)
        self.sql("""DROP TRIGGER pg06_refresh_gate ON phalanx.executions;
                    DROP FUNCTION phalanx.pg06_refresh_gate();""")
        self.start_pair()
        self.until(lambda: self.sql("SELECT count(*) FROM phalanx.executions WHERE dependency_wait_json IS NOT NULL"),
                   lambda value: value == "0", "Idle background refresh did not release all dependencies")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.reports"), "1")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.report_finalizations"), "0")
        self.assertEqual(self.wire(0, "/v1/writer", token=token)[0], 401)
        self.assertEqual(self.wire(1, self.route(item) + "/report")[1].decode(), markdown)
        self.assertEqual(len(dependents), 67)

    def test_twenty_barrier_receipt_claim_capacity_replacement_and_result_races(self):
        self.clients[0].call("/v1/dispatch/settings",
                             {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        self.sql(f"""CREATE FUNCTION phalanx.pg06_race_barrier() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN PERFORM pg_advisory_xact_lock({RACE_LOCK}); RETURN NEW; END $$;
            CREATE TRIGGER pg06_race_item BEFORE INSERT ON phalanx.work_items
            FOR EACH ROW EXECUTE FUNCTION phalanx.pg06_race_barrier();
            CREATE TRIGGER pg06_race_writer BEFORE INSERT ON phalanx.writers
            FOR EACH ROW EXECUTE FUNCTION phalanx.pg06_race_barrier();
            CREATE TRIGGER pg06_race_receipt BEFORE INSERT ON phalanx.request_receipts
            FOR EACH ROW EXECUTE FUNCTION phalanx.pg06_race_barrier();""")
        for repetition in range(20):
            with self.subTest(seed="pg06-fixed-order-v1", repetition=repetition):
                self.restart_quiescent_pair()
                payload = {"repository_id": "repo", "goal": f"Race {repetition} 🚀",
                           "target": "report"}
                key = f"pg06-intake-{repetition}"
                receipts = self.race("/v1/items", [payload, payload], key=key, controlled=True)
                self.assertEqual([code for code, _ in receipts], [201, 201], receipts)
                self.assertEqual(receipts[0][1], receipts[1][1])
                mismatch = self.race("/v1/items", [payload, {**payload, "goal": "different"}], key=key)
                self.assertEqual([code for code, _ in mismatch], [201, 409])
                contenders = self.race("/v1/items", [
                    {**payload, "goal": f"Different A {repetition}"},
                    {**payload, "goal": f"Different B {repetition}"}],
                    key=f"pg06-new-mismatch-{repetition}", controlled=True)
                self.assertEqual(sorted(code for code, _ in contenders), [201, 409], contenders)
                item = json.loads(receipts[0][1])
                route = self.route(item)
                tokens = [token_urlsafe(32), token_urlsafe(32)]
                claims = self.race(route + "/writer",
                                   [self.registration(item, token) for token in tokens],
                                   token=RUNNER, controlled=True)
                self.assertEqual(sorted(code for code, _ in claims), [200, 409], claims)
                winner = next(i for i, (code, _) in enumerate(claims) if code == 200)
                binding, old_token = json.loads(claims[winner][1]), tokens[winner]
                tokens = [token_urlsafe(32), token_urlsafe(32)]
                replaced = self.race(route + "/writer", [
                    self.registration(binding, token, replaces=binding["writer"]["id"],
                                      replaced_stopped=True) for token in tokens],
                    token=RUNNER, controlled=True)
                self.assertEqual(sorted(code for code, _ in replaced), [200, 409], replaced)
                winner = next(i for i, (code, _) in enumerate(replaced) if code == 200)
                binding, token = json.loads(replaced[winner][1]), tokens[winner]
                self.assertEqual(self.wire(1, "/v1/writer", token=old_token)[0], 401)
                self.assertEqual(self.sql("SELECT count(*) FROM phalanx.writers WHERE ended_at IS NULL"), "1")
                self.assertEqual(self.sql("SELECT count(*) FROM phalanx.attempts WHERE ended_at IS NULL"), "1")
                spare = [self.item(f"Capacity {repetition}-{i}") for i in range(2)]
                capacity = self.race_calls([
                    (i, self.route(row) + "/writer", self.registration(row, token_urlsafe(32)),
                     {"token": RUNNER}) for i, row in enumerate(spare)])
                self.assertEqual([code for code, _ in capacity], [409, 409])
                markdown = f"# Race {repetition} 🚀\n"
                for evidence in ({"report_markdown": markdown}, {"report_revision": digest(markdown)},
                                 {"report_revision": digest(markdown)}):
                    result = {"attempt_id": binding["writer"]["attempt_id"],
                              "stage": binding["state"]["stage"], "expected_version": binding["version"],
                              "outcome": "succeeded", **evidence}
                    result_key = f"pg06-result-{repetition}-{binding['state']['stage']}"
                    results = self.race(route + "/result", [result, result],
                                        token=token, key=result_key, controlled=True)
                    stored = self.sql("SELECT encode(convert_to(response_json,'UTF8'),'hex') FROM phalanx.request_receipts "
                                      f"WHERE idempotency_key=phalanx.bytes('{result_key}')")
                    if result["stage"] == "report_storage":
                        self.assertEqual([code for code, _ in results], [200, 200], results)
                        self.assertTrue(any(raw.hex() == stored for _, raw in results))
                    else:
                        self.assertEqual([code for code, _ in results], [200, 200], results)
                        replay = self.wire(1, route + "/result", result, token=token, key=result_key)
                        self.assertEqual(replay[0], 200, replay)
                        self.assertEqual(stored, replay[1].hex())
                    binding = next(json.loads(raw) for code, raw in results if code == 200)
                self.until(lambda: self.sql("SELECT count(*) FROM phalanx.reports"),
                           lambda value: int(value) == repetition + 1, "Missing terminal report")
                self.assertEqual(self.wire(1, "/v1/writer", token=token)[0], 401)
                self.assertEqual(self.sql("SELECT count(*) FROM phalanx.writers WHERE ended_at IS NULL"), "0")
                self.assertEqual(self.sql("SELECT count(*) FROM phalanx.attempts WHERE ended_at IS NULL"), "0")
                history = self.clients[1].call(route + "/timeline")
                versions = [event["version"] for event in history]
                self.assertEqual(len(versions), len(set(versions)))
                self.assertEqual(sum(event["event"] == "result" for event in history), 3)
                self.assertEqual(self.wire(0, route + "/report")[1].decode(), markdown)
        # Competing different-item admissions must grant the last slot exactly once.
        self.restart_quiescent_pair()
        for repetition in range(20):
            rows = [self.item(f"Last slot {repetition}-{i}") for i in range(2)]
            claims = self.race_calls([
                (i, self.route(row) + "/writer", self.registration(row, token_urlsafe(32)),
                 {"token": RUNNER}) for i, row in enumerate(rows)], controlled=True)
            self.assertEqual(sorted(code for code, _ in claims), [200, 409], claims)
            binding = next(json.loads(raw) for code, raw in claims if code == 200)
            settings = self.clients[1].call("/v1/dispatch/settings")
            self.assertEqual((settings["active_writers"], settings["building_writers"]), (1, 1))
            self.clients[0].call(self.route(binding) + "/writer/withdraw", {
                "writer_id": binding["writer"]["id"], "captain_id": self.captain["id"],
                "reason": "Synthetic unlaunched race winner cleanup"})

    def test_owner_reply_steering_stop_and_historical_receipt_bytes(self):
        payload = {"repository_id": "repo", "goal": "Historical 🚀", "target": "report"}
        code, raw = self.wire(0, "/v1/items", payload, key="historical")
        self.assertEqual(code, 201)
        item = json.loads(raw)
        historical = (json.dumps(item, ensure_ascii=True, indent=2)
                      .replace('"version": 1,', '"version": 1e0,') + "\n").encode()
        self.assertIn(b"1e0", historical)
        self.sql("UPDATE phalanx.request_receipts SET response_json="
                 f"convert_from(decode('{historical.hex()}','hex'),'UTF8') WHERE idempotency_key=phalanx.bytes('historical')")
        self.assertEqual(self.wire(1, "/v1/items", payload, key="historical"), (201, historical))
        route = self.route(item)
        steering = self.race_calls([
            (i, route, {"expected_version": 1, "priority": priority}, {"method": "PATCH"})
            for i, priority in enumerate(("urgent", "low"))])
        self.assertEqual(sorted(code for code, _ in steering), [200, 409], steering)
        item = self.clients[1].call("/v1/items/" + item["id"])
        token = token_urlsafe(32)
        binding = self.clients[0].call(route + "/writer", self.registration(item, token))
        asked = self.submit(token, binding, outcome="needs_input", question={
            "prompt": "Synthetic owner decision", "options": ["Continue", "Stop"],
            "handoff": "Retain this exact writer"})
        replies = self.race(route + "/reply", [
            {"expected_version": asked["version"], "answer": answer} for answer in ("Continue", "Stop")],
            key="owner-reply")
        self.assertEqual(sorted(code for code, _ in replies), [200, 409], replies)
        writer = APIClient(self.urls[1], token, timeout=WAIT_SECONDS)
        resumed = writer.call("/v1/writer/attempt", method="POST")
        self.assertEqual(resumed["writer"]["id"], binding["writer"]["id"])
        self.assertNotEqual(resumed["writer"]["attempt_id"], binding["writer"]["attempt_id"])
        self.assertEqual(self.wire(0, route + "/result", {
            "expected_version": binding["version"], "attempt_id": binding["writer"]["attempt_id"],
            "stage": "report_drafting", "outcome": "succeeded", "report_markdown": "stale"}, token=token)[0], 409)
        code, stopped = self.wire(0, route + "/cancel", {
            "expected_version": resumed["version"], "reason": "Owner stop"})
        self.assertEqual(code, 200, stopped)
        stopped = json.loads(stopped)
        self.assertEqual(stopped["state"]["stopping"], "cancelled")
        self.assertEqual(self.wire(1, route + "/result", {
            "expected_version": stopped["version"], "attempt_id": resumed["writer"]["attempt_id"],
            "stage": "report_drafting", "outcome": "succeeded", "report_markdown": "after stop"}, token=token)[0], 409)
        self.clients[0].call(route + "/writer/withdraw", {
            "writer_id": binding["writer"]["id"], "captain_id": self.captain["id"],
            "stopped": True, "reason": "Synthetic native process confirmed stopped"})
        self.until(lambda: self.sql("SELECT count(*) FROM phalanx.reports"),
                   lambda value: value == "1", "Cancellation did not produce exactly one report")
        self.kill_pair()
        self.start_pair()
        self.assertEqual(self.wire(0, "/v1/writer", token=token)[0], 401)
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.reports"), "1")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.writers WHERE ended_at IS NULL"), "0")

    def test_rework_priority_handoff_and_stale_observation_fences(self):
        self.clients[0].call("/v1/dispatch/settings",
                             {"max_writers": 3, "max_building_writers": 1}, method="PUT")
        item = self.item("PR rework", target="ready_for_check_in", target_branch="main")
        route = self.route(item)
        token = token_urlsafe(32)
        binding = self.clients[0].call(route + "/writer", self.registration(item, token))
        head, changed = "a" * 40, "d" * 40
        for evidence in ({"candidate": head}, {"reviewed_candidate": head},
                         {"pr_url": "https://github.com/e/r/pull/42"}):
            binding = self.submit(token, binding, **evidence)
        writer = APIClient(self.urls[0], token, timeout=WAIT_SECONDS)

        def capacity(phase, **fields):
            current = writer.call("/v1/writer")
            return writer.call("/v1/writer/capacity", {
                "phase": phase, "expected_revision": current["writer"]["capacity_revision"], **fields})

        row = self.item("Occupy Building")
        occupied = self.clients[0].call(self.route(row) + "/writer",
                                        self.registration(row, token_urlsafe(32)))
        waiting = capacity("building")
        self.assertFalse(waiting["writer"]["building"])
        self.clients[0].call(self.route(row) + "/writer/withdraw", {
            "writer_id": occupied["writer"]["id"], "captain_id": self.captain["id"],
            "reason": "Synthetic unlaunched capacity holder"})
        fresh = self.item("New builds cannot jump rework")
        claims = self.race_calls([
            (0, "/v1/writer/capacity", {"phase": "building",
                "expected_revision": waiting["writer"]["capacity_revision"]}, {"token": token}),
            (1, self.route(fresh) + "/writer", self.registration(fresh, token_urlsafe(32)), {"token": RUNNER})])
        self.assertEqual([code for code, _ in claims], [200, 409], claims)
        self.assertTrue(json.loads(claims[0][1])["writer"]["building"])
        released = capacity("delivering", handoff_head=changed)
        old_revision = released["writer"]["capacity_revision"]
        capacity("building")
        self.assertEqual(self.wire(1, "/v1/writer/capacity", {
            "phase": "delivering", "handoff_head": head, "expected_revision": old_revision}, token=token)[0], 409)
        capacity("delivering", handoff_head=changed)
        observation = {"observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
                       "checks": "satisfied", "pr": {
                           "number": 42, "state": "open", "merged": False, "draft": False, "mergeable": True,
                           "head_ref": item_branch(item["id"]), "head_sha": head,
                           "base_ref": "main", "base_sha": "b" * 40}}
        runner = APIClient(self.urls[1], RUNNER, timeout=WAIT_SECONDS)
        runner.call(route + "/github-observation", observation)
        self.assertIsNone(self.clients[0].call("/v1/items/" + item["id"])["execution"]["state"]["final_output"])
        observation["observed_at"] = datetime.now(UTC).isoformat()
        observation["pr"]["head_sha"] = changed
        runner.call(route + "/github-observation", observation)
        self.until(lambda: self.sql("SELECT count(*) FROM phalanx.writers WHERE ended_at IS NULL"),
                   lambda value: value == "0", "Current-head observation failed to finish ready target")
        self.assertEqual(self.wire(0, "/v1/writer", token=token)[0], 401)


class PostgresHTTPDeliveryTest(PostgresHTTPFixture, unittest.TestCase):
    def test_unchanged_cli_captain_writer_reconciler_and_scribe(self):
        source, checkout = self.root / "source", self.root / "checkout"
        source.mkdir()
        git(source, "init", "-q", "-b", "main")
        (source / "README.md").write_text("Synthetic PG07 repository\n", encoding="utf-8")
        git(source, "add", ".")
        git(source, "commit", "-q", "-m", "Synthetic initial commit")
        git(self.root, "clone", "-q", str(source), str(checkout))
        remote = "https://github.com/e/r.git"
        git(checkout, "remote", "set-url", "origin", remote)
        serve_origin_locally(self, remote, source.as_uri())
        config = {"base_url": self.urls[0], "runtime": "native", "session_workspace": "synthetic",
                  "worktrees": str(self.root / "worktrees"),
                  "repositories": {"repo": {"checkout": str(checkout), "base_branch": "main"}}}
        charter = {"revision": "pg07-synthetic-charter", "repositories": ["repo"],
                   "shift": {"max_hours": 4}}
        runner = APIClient(self.urls[0], RUNNER, timeout=WAIT_SECONDS)
        captain = shift.start(runner.call, charter, "pg07-captain", config=config)["captain"]["id"]
        self.assertEqual(shift.heartbeat(runner.call, charter, captain, config=config)
                         ["captain"]["id"], captain)

        def cli(*arguments, cwd=None, code=0):
            result = run_cli(list(arguments), cwd=cwd,
                             env={"PHALANX_API_URL": self.urls[0], "PHALANX_OWNER_TOKEN": OWNER})
            self.assertEqual(result.returncode, code, result.stderr)
            return json.loads(result.stdout) if code == 0 else result.stderr

        def launch(item):
            # The synthetic GitHub remote must not reach github.com.
            with patch("phalanx.publication.check_access", return_value={"status": "verified"}):
                reservation = shift.launch(runner.call, config, charter, captain, item["id"])
            route = self.route(item)
            runner.call(route + "/writer", {
                "captain_id": captain, "writer_id": reservation["writer"]["id"],
                "session_id": "pg07-synthetic-" + item["id"]}, method="PATCH")
            return Path(reservation["worktree"])

        def result(worktree, evidence):
            binding = cli("work", "status", cwd=worktree)
            path = self.root / "result.json"
            path.write_text(json.dumps({"outcome": "succeeded", **evidence}), encoding="utf-8")
            return cli("work", "result", "--attempt", binding["writer"]["attempt_id"],
                       "--file", str(path), cwd=worktree)

        report = cli("intake", "repo", "PG07 actual clients report", "--target", "report",
                     "--key", "pg07-client-report")
        self.assertIn(report["id"], shift.status(runner.call, charter, captain)["pickup_candidates"])
        worktree = launch(report)
        binding = cli("work", "status", cwd=worktree)
        old_attempt = binding["writer"]["attempt_id"]
        asked = cli("work", "question", "Synthetic audience?", "--attempt", old_attempt,
                    "--handoff", "Synthetic report handoff", "--option", "Operators", cwd=worktree)
        self.assertEqual(asked["state"]["status"], "waiting_for_input")
        cli("reply", report["id"], report["execution"]["id"], "Operators",
            "--version", str(asked["version"]), "--key", "pg07-client-reply")
        resumed = cli("work", "next", cwd=worktree)
        self.assertEqual(resumed["last_reply"]["answer"], "Operators")
        self.assertNotEqual(resumed["writer"]["attempt_id"], old_attempt)
        self.assertIn("is not open", cli(
            "work", "question", "Stale", "--attempt", old_attempt, "--handoff", "Old", cwd=worktree, code=1))
        markdown = "# Synthetic PG07 report\n"
        result(worktree, {"report_markdown": markdown})
        for server in self.servers:
            self.stop_server(server)
        self.start_pair()
        replay = cli("intake", "repo", "PG07 actual clients report", "--target", "report",
                     "--key", "pg07-client-report")
        self.assertEqual(replay, report)
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.transition_history WHERE event='intake'"), "1")
        config["base_url"] = self.urls[0]
        runner = APIClient(self.urls[0], RUNNER, timeout=WAIT_SECONDS)
        path = shift.credential_path(worktree)
        credential = json.loads(path.read_text(encoding="utf-8"))
        credential["base_url"] = self.urls[0]
        path.write_text(json.dumps(credential), encoding="utf-8")
        self.assertEqual(cli("work", "status", cwd=worktree)["state"]["stage"], "report_review")
        result(worktree, {"report_revision": digest(markdown)})
        result(worktree, {"report_revision": digest(markdown)})
        self.url = self.urls[0]
        self.wait_execution(report["id"], "completed")
        self.assertEqual(self.wire(0, self.route(report) + "/report"), (200, markdown.encode()))

        item = cli("intake", "repo", "PG07 simulated observed PR", "--key", "pg07-client-pr")
        dependent = cli("intake", "repo", "PG07 actual merge dependency", "--target", "report",
                        "--after", item["id"] + ":checked_in", "--key", "pg07-client-dependent")
        self.assertEqual(len(dependent["execution"]["unmet_dependencies"]), 1)
        worktree = launch(item)
        git(worktree, "commit", "-q", "--allow-empty", "-m", "Synthetic PG07 change")
        head = git(worktree, "rev-parse", "HEAD")
        result(worktree, {"candidate": head})
        result(worktree, {"reviewed_candidate": head})
        primary = "https://github.com/e/r/pull/7"
        result(worktree, {"pr_url": primary})
        merged = replace(pull_request(head, item_branch(item["id"]), state="closed"),
                         url=primary, head_repository="e/r", base_repository="e/r", head_owner="e",
                         merged=True, merge_commit_sha=head, merged_at=datetime.now(UTC).isoformat())
        github = FakeGitHub([merged], parents=(head, head))
        reconciler = Reconciler(
            {"reconciler_id": "pg07-synthetic", "repositories": config["repositories"]},
            self.root / "reconciler", runner, github_token="synthetic-unused",
            github_client=lambda *args, **kwargs: github)
        self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})
        done = cli("inspect", item["id"])["execution"]["state"]
        self.assertEqual(done["final_output"]["merge_commit"], head)
        self.assertEqual(done["status"], "completed")
        self.assertIsNotNone(launch(dependent))
        for route, token, body, expected in (
                ("/v1/items", "", {"repository_id": "repo", "goal": "unauthorized"}, 401),
                ("/v1/items", RUNNER, {"repository_id": "repo", "goal": "wrong role"}, 403),
                ("/v1/owner/status", RUNNER, None, 403),
                ("/v1/runner/status", OWNER, None, 403),
                ("/operator/", OWNER, None, 200)):
            self.assertEqual(self.wire(0, route, body, token=token)[0], expected)
        self.evidence.update(
            clients=["unchanged CLI entrypoint", "shift start/heartbeat/status/launch",
                     "scoped work CLI", "Reconciler.run_pass"],
            provider="synthetic FakeGitHub; no GitHub request or native session launched",
            report_after_restart=True, cold_cli_receipt_replayed=True, stale_attempt_rejected=True, question_reply=True,
            simulated_merge_releases_dependency=True)

    def test_two_process_receipts_capacity_fences_and_restart_finalization(self):
        payload = {"repository_id": "repo", "goal": "Receipt 🚀", "target": "report"}
        pair = self.race("/v1/items", [payload, payload], key="same-intake")
        self.assertEqual([code for code, _ in pair], [201, 201], pair)
        self.assertEqual(pair[0][1], pair[1][1])
        item = json.loads(pair[0][1])
        changed = self.race("/v1/items", [payload, {**payload, "goal": "changed"}], key="same-intake")
        self.assertEqual([code for code, _ in changed], [201, 409])
        changed = self.race("/v1/items", [
            {**payload, "goal": "racing A"}, {**payload, "goal": "racing B"}], key="changed-intake")
        self.assertEqual(sorted(code for code, _ in changed), [201, 409])
        self.assertEqual(len(self.clients[1].call(f"/v1/items/{item['id']}/executions")), 1)
        operator_route = "/v1/operator/executions?limit=1&q=Receipt"
        request = Request(self.urls[0] + operator_route,
                          headers={"Authorization": "Bearer " + OWNER})
        with urlopen(request, timeout=WAIT_SECONDS) as response:
            etag = response.headers["ETag"]
            snapshot = json.load(response)
        self.assertEqual(len(snapshot["items"]), 1)
        request = Request(self.urls[1] + operator_route,
                          headers={"Authorization": "Bearer " + OWNER, "If-None-Match": etag})
        try:
            response = urlopen(request, timeout=WAIT_SECONDS)
        except HTTPError as error:
            response = error
        with response:
            self.assertEqual(response.status, 304)
            self.assertEqual(response.read(), b"")

        self.clients[0].call("/v1/dispatch/settings",
                             {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        route = f"/v1/items/{item['id']}/executions/{item['execution']['id']}"
        tokens = [token_urlsafe(32), token_urlsafe(32)]
        bodies = [{"expected_version": 1, "captain_id": self.captain["id"],
                   "runtime": "native", "nonce": token_urlsafe(16), "token_digest": digest(token)}
                  for token in tokens]
        claims = self.race(route + "/writer", bodies, token=RUNNER)
        self.assertEqual(sorted(code for code, _ in claims), [200, 409], claims)
        winner = next(index for index, (code, _) in enumerate(claims) if code == 200)
        binding, token = json.loads(claims[winner][1]), tokens[winner]
        original_body = bodies[winner]
        replay = self.wire(1 - winner, route + "/writer", original_body, token=RUNNER)
        self.assertEqual(replay[0], 200, replay)
        self.assertEqual(json.loads(replay[1])["writer"]["id"], binding["writer"]["id"])
        self.assertEqual(self.wire(0, route + "/writer",
                                  {**original_body, "token_digest": digest("different")}, token=RUNNER)[0], 409)

        self.clients[0].call("/v1/dispatch/settings",
                             {"max_writers": 2, "max_building_writers": 2}, method="PUT")
        spare = [self.clients[index].call("/v1/items", {**payload, "goal": f"spare {index}"})
                 for index in range(2)]
        spare_bodies = [{"expected_version": 1, "captain_id": self.captain["id"],
                         "runtime": "native", "nonce": token_urlsafe(16),
                         "token_digest": digest(token_urlsafe(32))} for _ in spare]
        with ThreadPoolExecutor(max_workers=2) as pool:
            admissions = [pool.submit(self.wire, index,
                          f"/v1/items/{row['id']}/executions/{row['execution']['id']}/writer",
                          spare_bodies[index], token=RUNNER) for index, row in enumerate(spare)]
            admissions = [future.result() for future in admissions]
        self.assertEqual(sorted(code for code, _ in admissions), [200, 409], admissions)
        settings = self.clients[0].call("/v1/dispatch/settings",
                                       {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        self.assertEqual((settings["active_writers"], settings["building_writers"]), (2, 2))
        extra = next(json.loads(body) for code, body in admissions if code == 200)
        self.clients[0].call(
            f"/v1/items/{extra['item_id']}/executions/{extra['id']}/writer/withdraw",
            {"writer_id": extra["writer"]["id"], "captain_id": self.captain["id"],
             "reason": "synthetic unlaunched writer cleanup"})

        markdown = "# Durable 🚀\n"
        result = {"attempt_id": binding["writer"]["attempt_id"], "stage": "report_drafting",
                  "expected_version": binding["version"], "outcome": "succeeded",
                  "report_markdown": markdown}
        results = self.race(route + "/result", [result, result], token=token, key="same-result")
        self.assertEqual([code for code, _ in results], [200, 200], results)
        self.assertEqual(results[0][1], results[1][1])
        mismatch = self.wire(0, route + "/result", {**result, "report_markdown": "changed"},
                             token=token, key="same-result")
        self.assertEqual(mismatch[0], 409)
        binding = json.loads(results[0][1])
        self.assertEqual(self.wire(1, route + "/result", result, token=token, key="stale-result")[0], 409)
        history = self.clients[0].call(route + "/timeline")
        versions = [event["version"] for event in history if event["event"] == "result"]
        self.assertEqual(len(versions), len(set(versions)))

        # Replacement races retain one writer/attempt and exactly one capacity.
        tokens = [token_urlsafe(32), token_urlsafe(32)]
        replacements = [{**original_body, "expected_version": binding["version"],
                         "nonce": token_urlsafe(16), "token_digest": digest(new_token),
                         "replaces": binding["writer"]["id"], "replaced_stopped": True}
                        for new_token in tokens]
        replaced = self.race(route + "/writer", replacements, token=RUNNER)
        self.assertEqual(sorted(code for code, _ in replaced), [200, 409], replaced)
        winner = next(index for index, (code, _) in enumerate(replaced) if code == 200)
        binding, new_token = json.loads(replaced[winner][1]), tokens[winner]
        self.assertEqual(self.wire(0, "/v1/writer", token=token)[0], 401)
        token = new_token
        settings = self.clients[0].call("/v1/dispatch/settings")
        self.assertEqual((settings["active_writers"], settings["building_writers"]), (1, 1))
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.writers WHERE ended_at IS NULL"), "1")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.attempts WHERE ended_at IS NULL"), "1")

        review = {
            "attempt_id": binding["writer"]["attempt_id"], "stage": "report_review",
            "expected_version": binding["version"], "outcome": "succeeded",
            "report_revision": digest(markdown)}
        reviews = self.race(route + "/result", [
            {**review, "report_review_notes": "A"}, {**review, "report_review_notes": "B"}],
            token=token, key="changed-review")
        self.assertEqual(sorted(code for code, _ in reviews), [200, 409], reviews)
        binding = next(json.loads(body) for code, body in reviews if code == 200)
        # Force phase two to roll back to its savepoint, preserving committed
        # intent/receipt/backoff. Nothing touches a live DB or service.
        self.sql("""CREATE FUNCTION phalanx.pg03_reject_delete() RETURNS trigger LANGUAGE plpgsql
                    AS $$ BEGIN RAISE EXCEPTION 'synthetic finalization delete failure' USING ERRCODE='23514'; END $$;
                    CREATE TRIGGER pg03_reject_delete BEFORE DELETE ON phalanx.report_finalizations
                    FOR EACH ROW EXECUTE FUNCTION phalanx.pg03_reject_delete();""")
        final = {"attempt_id": binding["writer"]["attempt_id"], "stage": "report_storage",
                 "expected_version": binding["version"], "outcome": "succeeded",
                 "report_revision": digest(markdown)}
        status, final_response = self.wire(1, route + "/result", final, token=token, key="final-intent")
        self.assertEqual(status, 200, final_response)
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.reports"), "0")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.report_finalizations WHERE failures>0"), "1")
        # The existing first response may include the eager phase-two result;
        # the immutable receipt always replays the committed phase-one bytes.
        status, final_bytes = self.wire(0, route + "/result", final, token=token, key="final-intent")
        self.assertEqual(status, 200, final_bytes)
        self.assertEqual(self.sql("SELECT encode(convert_to(response_json,'UTF8'),'hex') FROM phalanx.request_receipts "
                                  "WHERE idempotency_key=phalanx.bytes('final-intent')"), final_bytes.hex())
        for server in self.servers:
            self.stop_server(server)
        self.sql("""DROP TRIGGER pg03_reject_delete ON phalanx.report_finalizations;
                    DROP FUNCTION phalanx.pg03_reject_delete();
                    UPDATE phalanx.report_finalizations SET due_at=0;""")
        self.start_pair()
        self.url = self.urls[0]
        completed = self.wait_execution(item["id"], "completed")
        self.assertEqual(completed["state"]["final_output"]["reference"],
                         route + "/report")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.reports"), "1")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.report_finalizations"), "0")
        self.assertEqual(self.sql("SELECT encode(convert_to(response_json,'UTF8'),'hex') FROM phalanx.request_receipts "
                                  "WHERE idempotency_key=phalanx.bytes('final-intent')"), final_bytes.hex())
        code, report = self.wire(1, route + "/report")
        self.assertEqual(code, 200)
        self.assertEqual(report.decode(), markdown)

        client = APIClient(self.urls[0], OWNER, timeout=WAIT_SECONDS)
        settings = client.call("/v1/issue-scout")["settings"]
        client.call("/v1/issue-scout/settings", {
            "expected_revision": settings["revision"], "enabled": True, "cadence_minutes": 60,
            "author_login": "configured-owner", "author_id": 42, "repositories": ["repo"]},
            method="PUT")
        claims = self.race("/v1/issue-scout/claim",
                           [{"captain_id": self.captain["id"]}] * 2, token=RUNNER)
        self.assertEqual([code for code, _ in claims], [200, 200])
        nonempty = [json.loads(body)["claim"] for _, body in claims if json.loads(body)["claim"]]
        self.assertEqual(len(nonempty), 1)
        old_claim = nonempty[0]
        self.sql("UPDATE phalanx.issue_scout_passes SET lease_until=phalanx.bytes('2000-01-01T00:00:00+00:00')")
        claims = self.race("/v1/issue-scout/claim",
                           [{"captain_id": self.captain["id"]}] * 2, token=RUNNER)
        nonempty = [json.loads(body)["claim"] for _, body in claims if json.loads(body)["claim"]]
        self.assertEqual(len(nonempty), 1)
        current = nonempty[0]
        self.assertNotEqual(current["claim_id"], old_claim["claim_id"])
        page = {"claim_id": old_claim["claim_id"], "repository_id": "repo",
                "page": old_claim["page"], "verified_login": "configured-owner", "verified_id": 42,
                "issues": [{"number": 1, "author_login": "configured-owner", "author_id": 42,
                            "state": "open", "title": "Synthetic issue", "body": "Fixture",
                            "updated_at": "2026-01-01T00:00:00Z"}], "has_more": False,
                "last_updated_at": "2026-01-01T00:00:00Z"}
        scout_route = f"/v1/issue-scout/passes/{current['id']}/page"
        self.assertEqual(self.wire(0, scout_route, page, token=RUNNER)[0], 409)
        pages = self.race(scout_route, [{**page, "claim_id": current["claim_id"]}] * 2,
                          token=RUNNER, key="scout-page")
        self.assertEqual([code for code, _ in pages], [200, 200], pages)
        self.assertEqual(pages[0][1], pages[1][1])
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.issue_sources"), "1")
        self.assertEqual(self.sql("SELECT count(*) FROM phalanx.issue_sources WHERE item_id IS NOT NULL"), "1")

        # The same application must retain ready/draft/check-in ceilings on PG,
        # including enrichment of an already completed ready PR.
        for number, (target, mode) in enumerate((
                ("ready_for_check_in", "ready"), ("checked_in", "draft"),
                ("checked_in", "ready")), start=7):
            with self.subTest(target=target, mode=mode):
                row = client.call("/v1/items", {
                    "repository_id": "repo", "goal": f"PR {number}", "target": target,
                    "publication_mode": mode, "target_branch": "main"})
                item_id, execution_id = row["id"], row["execution"]["id"]
                pr_route = f"/v1/items/{item_id}/executions/{execution_id}"
                writer_token = token_urlsafe(32)
                binding = client.call(pr_route + "/writer", {
                    "expected_version": 1, "captain_id": self.captain["id"], "runtime": "native",
                    "nonce": token_urlsafe(16), "token_digest": digest(writer_token)})
                writer = APIClient(self.urls[1], writer_token, timeout=WAIT_SECONDS)
                head, base, merged = "a" * 40, "b" * 40, "c" * 40
                for evidence in ({"candidate": head}, {"reviewed_candidate": head},
                                 {"pr_url": f"https://github.com/e/r/pull/{number}"}):
                    binding = writer.call(pr_route + "/result", {
                        "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
                        "expected_version": binding["version"], "outcome": "succeeded", **evidence})
                self.assertEqual(binding["state"]["stage"], "delivery")
                runner = APIClient(self.urls[0], RUNNER, timeout=WAIT_SECONDS)
                observation = {"observed_at": datetime.now(UTC).isoformat(),
                               "target_base": "main", "checks": "satisfied",
                               "pr": {"number": number, "state": "open", "merged": False,
                                      "draft": mode == "draft", "mergeable": True, "head_ref": item_branch(item_id),
                                      "head_sha": head, "base_ref": "main", "base_sha": base}}
                runner.call(pr_route + "/github-observation", observation)
                current = client.call(f"/v1/items/{item_id}")["execution"]
                if mode == "draft":
                    self.assertEqual(current["state"]["status"], "completed")
                    self.assertTrue(current["state"]["final_output"]["draft"])
                    dependent = client.call("/v1/items", {
                        "repository_id": "repo", "goal": "Draft cannot satisfy ready", "target": "report",
                        "dependencies": [{"upstream_id": item_id, "milestone": "ready_for_check_in"}]})
                    self.assertEqual(len(dependent["execution"]["unmet_dependencies"]), 1)
                    continue
                self.assertEqual(current["state"]["status"],
                                 "completed" if target == "ready_for_check_in" else "waiting_for_external")
                dependent = client.call("/v1/items", {
                    "repository_id": "repo", "goal": "Needs actual merge", "target": "report",
                    "dependencies": [{"upstream_id": item_id, "milestone": "checked_in"}]})
                self.assertEqual(len(dependent["execution"]["unmet_dependencies"]), 1)
                observation["observed_at"] = datetime.now(UTC).isoformat()
                observation["pr"].update(state="closed", merged=True, merge_commit=merged,
                                         merge_method="merge", merged_at=datetime.now(UTC).isoformat())
                observation.pop("checks")
                runner.call(pr_route + "/github-observation", observation)
                current = client.call(f"/v1/items/{item_id}")["execution"]
                self.assertEqual(current["state"]["status"], "completed")
                self.assertEqual(current["state"]["final_output"]["merge_commit"], merged)
                # Actual claim revalidates dependencies atomically, even if a
                # peer's background projection refresh has not run yet.
                admitted = client.call(
                    f"/v1/items/{dependent['id']}/executions/{dependent['execution']['id']}/writer", {
                        "expected_version": 1, "captain_id": self.captain["id"], "runtime": "native",
                        "nonce": token_urlsafe(16), "token_digest": digest(token_urlsafe(32))})
                self.assertIsNotNone(admitted["writer"]["attempt_id"])
                client.call(
                    f"/v1/items/{admitted['item_id']}/executions/{admitted['id']}/writer/withdraw", {
                        "writer_id": admitted["writer"]["id"], "captain_id": self.captain["id"],
                        "reason": "synthetic unlaunched dependency proof"})


if __name__ == "__main__":
    unittest.main()
