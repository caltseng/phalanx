"""Real Linux PID-1/read-only/replacement acceptance, never a cloud validation."""

import hashlib
import json
import os
import socket
import subprocess
import time
import unittest

from harness import Harness


@unittest.skipUnless(os.environ.get("PHALANX_CONTAINER_STATE"),
                     "Explicit disposable container state directory required")
class ContainerAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = Harness.create(os.environ["PHALANX_CONTAINER_STATE"], 18080, 15432,
                               "unix:///var/run/docker.sock")
        cls.measurements = {"profile": "local Linux/amd64 Docker, NOT Cloud Run/Cloud SQL"}
        cls.addClassCleanup(cls.cleanup)
        cls.h.prerequisites()
        cls.h.call("build", "api", "migrator")
        cls.h.call("up", "-d", "--wait", "postgres")

    @classmethod
    def cleanup(cls):
        try:
            cls.h.call("down", "--volumes")
        finally:
            (cls.h.state / "acceptance.json").write_text(json.dumps(cls.measurements, indent=2) + "\n")

    def eventually_sql(self, query, expected, seconds=30):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.h.sql(query) == expected:
                return
            time.sleep(0.25)
        self.fail("Durable background fixture did not converge: " + query)

    def stop(self, signal):
        start = time.monotonic()
        container = self.h.call("ps", "-q", "api")
        self.h.run(self.h.docker + ["kill", "--signal", signal, container], timeout=15)
        code = self.h.run(self.h.docker + ["wait", container], timeout=11)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 10, "PID 1 exceeded the actual ten-second exit bound")
        self.measurements.setdefault("stops", []).append(
            {"signal": signal, "seconds": elapsed, "exit_code": code})
        return elapsed, code

    def replace(self):
        self.h.call("rm", "-f", "api")
        self.h.call("up", "-d", "api")
        self.h.wait_health()

    def seed_pending(self, suffix):
        code, raw = self.h.request("/v1/items", {
            "repository_id": "container-fixture", "goal": "Pending " + suffix, "target": "report"})
        self.assertEqual(code, 201)
        item = json.loads(raw)
        for index in range(40):
            code, _ = self.h.request("/v1/items", {
                "repository_id": "container-fixture", "goal": f"Dependent {suffix} {index}",
                "target": "report", "dependencies": [{"upstream_id": item["id"], "milestone": "report"}]})
            self.assertEqual(code, 201)
        # Savepoint failure retains the intent/receipt. Failed refresh deletion
        # rolls back the batch, leaving a durable cursor for replacement.
        self.h.sql("""
            CREATE FUNCTION phalanx.pg05_block() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN RAISE EXCEPTION 'synthetic harness interruption' USING ERRCODE='23514'; END $$;
            CREATE TRIGGER pg05_final BEFORE DELETE ON phalanx.report_finalizations
            FOR EACH ROW EXECUTE FUNCTION phalanx.pg05_block();
            CREATE TRIGGER pg05_refresh BEFORE DELETE ON phalanx.dependency_refresh_jobs
            FOR EACH ROW EXECUTE FUNCTION phalanx.pg05_block();""")
        route = f"/v1/items/{item['id']}/executions/{item['execution']['id']}/close-failure"
        request = {"expected_version": 1, "reason": "Synthetic " + suffix}
        key = "pg05-intent-" + suffix
        code, _ = self.h.request(route, request, key=key)
        self.assertEqual(code, 200)
        code, receipt = self.h.request(route, request, key=key)
        self.assertEqual(code, 200)
        self.assertEqual(self.h.sql("SELECT count(*) FROM phalanx.report_finalizations"), "1")
        self.assertNotEqual(self.h.sql("SELECT count(*) FROM phalanx.dependency_refresh_jobs"), "0")
        self.assertEqual(self.h.sql(
            "SELECT count(*) FROM phalanx.reports WHERE execution_id=phalanx.bytes('"
            + item["execution"]["id"] + "')"), "0")
        return item, route, request, key, receipt

    def unblock(self):
        self.h.sql("""
            DROP TRIGGER pg05_final ON phalanx.report_finalizations;
            DROP TRIGGER pg05_refresh ON phalanx.dependency_refresh_jobs;
            DROP FUNCTION phalanx.pg05_block();
            UPDATE phalanx.report_finalizations SET due_at=0;""")

    def verify_idle(self, fixture):
        item, route, request, key, receipt = fixture
        # Only SQL inspection during convergence: no incoming HTTP request can
        # be responsible for completing the finalization/refresh batches.
        self.eventually_sql("SELECT count(*) FROM phalanx.report_finalizations", "0")
        self.eventually_sql("SELECT count(*) FROM phalanx.dependency_refresh_jobs", "0")
        self.eventually_sql("SELECT count(*) FROM phalanx.dependency_audit WHERE cursor IS NOT NULL", "0")
        self.assertEqual(self.h.sql(
            "SELECT count(*) FROM phalanx.reports WHERE execution_id=phalanx.bytes('"
            + item["execution"]["id"] + "')"), "1")
        self.assertEqual(self.h.sql(
            "SELECT count(*) FROM phalanx.executions e JOIN phalanx.work_dependencies d ON d.item_id=e.item_id "
            "WHERE d.upstream_id=phalanx.bytes('" + item["id"] + "') "
            "AND e.dependency_wait_json LIKE '%failed%'"), "40")
        self.assertEqual(self.h.request(route, request, key=key), (200, receipt))
        self.measurements.setdefault("idle_recovery", []).append(
            {"item": item["id"], "report_count": 1, "refreshed_dependents": 40,
             "receipt_sha256": hashlib.sha256(receipt).hexdigest()})

    def test_readonly_pid1_idle_and_graceful_forced_replacement(self):
        h = self.h
        # Existing schema is mandatory, and startup refusal cannot initialize it.
        with self.assertRaises(RuntimeError):
            h.call("run", "--rm", "--no-deps", "api", timeout=30)
        self.assertEqual(h.sql("SELECT count(*) FROM pg_namespace WHERE nspname='phalanx'"), "0")
        h.initialize()
        h.call("stop", "api")
        # Recreate schema 9 on the disposable database: migration 010 only
        # added this table and its singleton row, 011 only added indexes,
        # 012 only added the issue-scout cursors and 013 only added the
        # host merge tables.
        h.sql("""
            BEGIN;
            DROP TABLE phalanx.merge_requests;
            DROP TABLE phalanx.merge_authorizations;
            DROP TABLE phalanx.issue_scout_cursors;
            DROP INDEX phalanx.reconciler_closed_outcome;
            DROP INDEX phalanx.reconciler_stopped_primary;
            DROP TABLE phalanx.maintenance_wake;
            DELETE FROM phalanx.schema_migrations WHERE version>=10;
            COMMIT;""")
        self.assertEqual(h.sql("SELECT max(version) FROM phalanx.schema_migrations"), "9")
        with self.assertRaisesRegex(RuntimeError, "PostgreSQL schema is incompatible; run explicit offline migration"):
            h.call("run", "-T", "--rm", "--no-deps", "-e", "PORT=8080", "-e", "PHALANX_MAINTENANCE_RECEIVER=0",
                   "api", timeout=30)
        h.call("run", "--rm", "--no-deps", "-e", "PHALANX_POSTGRES_RUNTIME_ROLE=phalanx_runtime",
               "migrator", "migrate")
        self.replace()
        self.assertEqual(h.sql("SELECT max(version) FROM phalanx.schema_migrations"), "13")
        self.assertEqual(h.sql("SELECT bool_and(has_table_privilege("
                               "'phalanx_runtime','phalanx.maintenance_wake',privilege)) "
                               "FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) AS privilege"), "t")
        h.smoke()
        admin_identity = json.loads(h.call("run", "--rm", "migrator", "--build-info"))
        self.assertEqual(admin_identity["revision"], h.tokens["SOURCE_REVISION"])
        self.assertEqual(admin_identity["migration_version"],
                         int(h.sql("SELECT max(version) FROM phalanx.schema_migrations")))
        self.assertEqual(h.sql("SELECT has_table_privilege("
                               "'phalanx_runtime','phalanx.import_receipt','INSERT,UPDATE,DELETE')"), "f")
        for table in ("retained_execution_affinity", "retained_dispatch_aging"):
            self.assertEqual(h.sql("SELECT has_table_privilege("
                                   f"'phalanx_runtime','phalanx.{table}','INSERT,UPDATE,DELETE')"), "f")
        env = dict(h.env, PHALANX_TEST_POSTGRES_DSN=(
            "postgres://phalanx_admin:" + h.tokens["ADMIN_PASSWORD"] + "@127.0.0.1:"
            + str(h.settings["pg_port"]) + "/phalanx?sslmode=disable"),
            PHALANX_REQUIRE_POSTGRES_TESTS="1", GOTOOLCHAIN="local", GOENV="off")
        native = subprocess.run(
            ["go", "-C", "server", "test", "-count=1", "-json", "./internal/postgres",
             "-run", "TestContainerStatementTransactionAndPrecommitBounds|TestRuntimePoolLocksSnapshotsAndCommitRecovery"],
            env=env, capture_output=True, text=True, timeout=180)
        (h.state / "native-container-tests.jsonl").write_text(native.stdout)
        self.assertEqual(native.returncode, 0, native.stdout + native.stderr)
        container = h.call("ps", "-q", "api")
        for template, expected in (
                ("{{.HostConfig.ReadonlyRootfs}}", "true"),
                ("{{.Config.User}}", "65532:65532"),
                ("{{.Path}}", "/app/phalanx-server"),
                ("{{len .Mounts}}", "0")):
            self.assertEqual(h.run(h.docker + ["inspect", "--format", template, container]), expected)
        identity = json.loads(h.call("exec", "-T", "api", "/app/phalanx-server", "--version"))
        self.assertEqual((identity["os"], identity["arch"]), ("linux", "amd64"))
        self.assertEqual(identity["revision"], h.tokens["SOURCE_REVISION"])
        self.assertEqual(h.sql("SHOW max_connections"), "24")
        self.measurements["tools"] = {
            "docker_server": h.run(h.docker + ["version", "--format", "{{.Server.Version}}"]),
            "compose": h.run(h.docker + ["compose", "version", "--short"]),
            "postgres": h.sql("SHOW server_version"),
            "max_connections": 24,
            "fsync": h.sql("SHOW fsync"),
        }
        self.measurements["image"] = {"user": "65532:65532", "read_only": True, "mounts": 0,
                                      "entrypoint_pid1": "/app/phalanx-server",
                                      "id": h.run(h.docker + ["inspect", "--format", "{{.Image}}", container]),
                                      **identity}

        for headers in ({}, {"Host": "localhost:8080", "Origin": "http://localhost:8080",
                              "Forwarded": "for=127.0.0.1;proto=https",
                              "X-Forwarded-For": "127.0.0.1", "X-Forwarded-Host": "localhost:8080"}):
            for path in ("/v1/items", "/operator/api/items"):
                code, _ = h.request(path, {"repository_id": "container-fixture", "goal": "forged"},
                                    token=False, headers=headers)
                self.assertEqual(code, 401)
        with self.assertRaises(RuntimeError):
            h.call("run", "--rm", "-e", "PHALANX_LOCAL_BOARD=1", "api", timeout=30)
        for flag in ("--host=", "--port=0"):
            with self.assertRaises(RuntimeError):
                h.call("run", "--rm", "api", flag, "--assets", "/app/assets", timeout=15)

        fixture = self.seed_pending("graceful")
        elapsed, code = self.stop("TERM")
        self.assertEqual(code, "0")
        self.unblock()
        self.replace()
        self.verify_idle(fixture)
        self.assertEqual(h.request("/internal/maintenance", {}, token=False)[0], 404)

        fixture = self.seed_pending("forced")
        self.stop("KILL")
        self.unblock()
        with self.assertRaisesRegex(RuntimeError, "The maintenance receiver requires all of"):
            h.call("run", "-T", "--rm", "--no-deps", "-e", "PHALANX_MAINTENANCE_RECEIVER=1",
                   "-e", "PHALANX_MAINTENANCE_MODE=external", "-e", "PHALANX_MAINTENANCE_AUDIT_EPOCH=1",
                   "api", timeout=30)
        self.assertEqual(h.sql("SELECT count(*) FROM phalanx.report_finalizations"), "1")

        receiver = h.call(
            "run", "-d", "--rm", "--no-deps", "-e", "PHALANX_MAINTENANCE_RECEIVER=1",
            "-e", "PHALANX_MAINTENANCE_MODE=receiver-only",
            "-e", "PHALANX_MAINTENANCE_AUDIENCE=https://phalanx-fixture-uc.a.run.app",
            "-e", "PHALANX_MAINTENANCE_QUEUE=projects/phalanx-fixture/locations/us-central1/queues/maintenance",
            "-e", "PHALANX_MAINTENANCE_TASK_IDENTITY=fixture-wake@phalanx-fixture.iam.gserviceaccount.com=111",
            "-e", "PHALANX_MAINTENANCE_SCHEDULER_IDENTITY=fixture-sweep@phalanx-fixture.iam.gserviceaccount.com=222",
            "api", timeout=30)
        try:
            self.verify_idle(fixture)
            self.assertEqual(h.request("/internal/maintenance", {}, token=False)[0], 401)
        finally:
            h.run(h.docker + ["stop", receiver], timeout=15)

        tables = ("reports", "request_receipts", "transition_history", "executions")
        def snapshot():
            return {table: hashlib.sha256(h.sql(
                f"SELECT coalesce(json_agg(t ORDER BY t::text)::text,'[]') FROM phalanx.{table} t"
            ).encode()).hexdigest() for table in tables}
        before = snapshot()
        h.call("down")  # Named PostgreSQL volume retained; both containers replaced.
        h.up()
        self.eventually_sql("SELECT count(*) FROM phalanx.dependency_audit WHERE cursor IS NOT NULL", "0")
        self.assertEqual(snapshot(), before)
        self.measurements["down_up_persistence"] = before

        # A partial body has dispatched readBody but cannot finish. The 100
        # response proves acceptance before TERM, exercising the real 8s drain.
        with socket.create_connection(("127.0.0.1", h.settings["api_port"]), timeout=15) as slow:
            slow.sendall(b"POST /v1/items HTTP/1.1\r\nHost: localhost\r\n"
                         b"Content-Type: application/json\r\nContent-Length: 100\r\n"
                         b"Expect: 100-continue\r\n\r\n")
            self.assertIn(b"100 Continue", slow.recv(4096))
            elapsed, code = self.stop("TERM")
        self.assertGreaterEqual(elapsed, 8)
        self.assertEqual(code, "1")  # Explicit drain-expiry error, never false graceful success.
        self.measurements["eight_second_drain"] = elapsed


if __name__ == "__main__":
    unittest.main()
