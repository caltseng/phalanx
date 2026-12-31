"""Disposable Linux container proof for request-driven maintenance."""

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import time
import unittest

from harness import Harness, ROOT


START = 1_800_000_000
MAINTENANCE = "/internal/maintenance"
SETTINGS = {
    "PHALANX_MAINTENANCE_RECEIVER": "1",
    "PHALANX_MAINTENANCE_MODE": "external",
    "PHALANX_MAINTENANCE_AUDIT_EPOCH": "10",
    "PHALANX_MAINTENANCE_AUDIENCE": "https://fixture.run.app",
    "PHALANX_MAINTENANCE_QUEUE": "projects/fixture/locations/us-central1/queues/maintenance",
    "PHALANX_MAINTENANCE_TASK_IDENTITY": "fixture-task@fixture.iam.gserviceaccount.com=111111111111111111111",
    "PHALANX_MAINTENANCE_SCHEDULER_IDENTITY": "fixture-scheduler@fixture.iam.gserviceaccount.com=222222222222222222222",
}


@unittest.skipUnless(os.environ.get("PHALANX_CONTAINER_STATE"),
                     "Explicit disposable state directory and local Linux Docker required")
class ExternalMaintenance(unittest.TestCase):
    def test_external_pid1_recovers_on_both_sides_of_commit(self):
        state = Path(os.environ["PHALANX_CONTAINER_STATE"]) / "external"
        h = Harness.create(state, 18081, 15433, "unix:///var/run/docker.sock")
        self.addCleanup(h.call, "down", "--volumes")
        h.initialize()
        h.smoke()

        binary = state / "external-fixture"
        build_env = dict(h.env, GOOS="linux", GOARCH="amd64", CGO_ENABLED="0", GOTOOLCHAIN="local", GOENV="off")
        subprocess.run(["go", "-C", "server", "test", "-c", "-o", str(binary), "./cmd/phalanx-server"],
                       cwd=ROOT, env=build_env, check=True, timeout=180)
        subprocess.run([str(binary), "-test.run=^TestWriteExternalFixture$"], cwd=ROOT, check=True, timeout=30,
                       env=dict(h.env, **SETTINGS, PHALANX_EXTERNAL_FIXTURE_OUTPUT=str(state)))
        tokens = {name: (state / (name + ".jwt")).read_text() for name in ("scheduler", "task")}
        for name in tokens:
            (state / (name + ".jwt")).unlink()

        h.sql("""
            CREATE FUNCTION phalanx.fixture_block() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN RAISE EXCEPTION 'fixture seed' USING ERRCODE='23514'; END $$;
            CREATE TRIGGER fixture_block BEFORE DELETE ON phalanx.report_finalizations
            FOR EACH ROW EXECUTE FUNCTION phalanx.fixture_block();""")
        for index in range(33):
            code, raw = h.request("/v1/items", {
                "repository_id": "container-fixture", "goal": f"Report {index}", "target": "report"},
                key=f"external-item-{index}")
            self.assertEqual(code, 201)
            item = json.loads(raw)
            route = f"/v1/items/{item['id']}/executions/{item['execution']['id']}/close-failure"
            code, _ = h.request(route, {"expected_version": 1, "reason": "Synthetic failure"},
                                key=f"external-intent-{index}")
            self.assertEqual(code, 200)
        h.call("stop", "api")
        h.call("rm", "-f", "api")
        h.sql("""
            DROP TRIGGER fixture_block ON phalanx.report_finalizations;
            DROP FUNCTION phalanx.fixture_block();
            UPDATE phalanx.report_finalizations SET due_at=0;""")

        override = state / "external.json"

        def eventually(probe, reason):
            end = time.monotonic() + 30
            while time.monotonic() < end:
                if probe():
                    return
                time.sleep(0.1)
            self.fail(reason)

        def logs(container):
            return h.run(h.docker + ["logs", container], timeout=10)

        def startup(seconds, *, block_wake=False):
            override.write_text(json.dumps({"services": {"api": {
                "entrypoint": ["/external-fixture"],
                "command": ["-test.run=^TestExternalFixtureProcess$", "-test.v"],
                "environment": dict(SETTINGS, PHALANX_EXTERNAL_FIXTURE_CLOCK=str(seconds),
                                    PHALANX_EXTERNAL_FIXTURE_BLOCK_WAKE="1" if block_wake else "0"),
                "volumes": [f"{binary}:/external-fixture:ro", f"{state / 'jwks.json'}:/fixture-jwks.json:ro"],
            }}}))
            compose = h.compose + ["-f", str(override)]
            start = time.monotonic()
            h.run(compose + ["up", "-d", "--no-deps", "--force-recreate", "api"])
            container = h.run(compose + ["ps", "-q", "api"])

            eventually(lambda: "Phalanx Go server listening" in logs(container), "external PID 1 did not listen")
            print(f"External PID 1: Compose start to API readiness {time.monotonic() - start:.2f}s", flush=True)
            self.assertEqual(h.run(h.docker + ["inspect", "--format", "{{.Path}} {{.HostConfig.ReadonlyRootfs}}",
                                              container]), "/external-fixture true")
            self.assertEqual(h.sql("SELECT requested_epoch FROM phalanx.maintenance_wake"), "10")
            return container

        def stop(container, signal, expected):
            start = time.monotonic()
            h.run(h.docker + ["kill", "--signal", signal, container], timeout=10)
            self.assertEqual(h.run(h.docker + ["wait", container], timeout=10), expected)
            self.assertLess(time.monotonic() - start, 10)
            print(f"External PID 1: {signal}, exit {expected}, {time.monotonic() - start:.2f}s", flush=True)

        def counts(intents, reports):
            self.assertEqual(h.sql("SELECT count(*) FROM phalanx.report_finalizations"), str(intents))
            self.assertEqual(h.sql("SELECT count(*) FROM phalanx.reports"), str(reports))
            self.assertEqual(h.sql(
                "SELECT count(*) || ':' || count(DISTINCT execution_id) FROM phalanx.transition_history "
                "WHERE event=phalanx.bytes('finalize') AND phalanx.json_document(details_json)->>'report' IS NOT NULL"),
                f"{reports}:{reports}")

        def wake(generation=None):
            role = "scheduler" if generation is None else "task"
            headers = {"Authorization": "Bearer " + tokens[role]}
            if generation is not None:
                headers.update({"X-CloudTasks-TaskName": generation, "X-CloudTasks-QueueName": "maintenance"})
            # An empty body is required; the harness's JSON helper would send {}.
            connection = http.client.HTTPConnection("127.0.0.1", h.settings["api_port"], timeout=15)
            try:
                connection.request("POST", MAINTENANCE, headers=headers)
                with connection.getresponse() as response:
                    return response.status
            finally:
                connection.close()

        h.sql("""
            CREATE FUNCTION phalanx.fixture_precommit() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN PERFORM pg_sleep(20); RETURN OLD; END $$;
            CREATE CONSTRAINT TRIGGER fixture_precommit AFTER DELETE ON phalanx.report_finalizations
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION phalanx.fixture_precommit();""")
        def at_commit():
            eventually(lambda: h.sql(
                "SELECT count(*) FROM pg_stat_activity WHERE usename='phalanx_runtime' "
                "AND wait_event='PgSleep' AND lower(query)='commit'") == "1", "report transaction did not reach COMMIT")

        before = startup(START)
        counts(33, 0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(wake)
            at_commit()
            stop(before, "TERM", "0")
            self.assertEqual(request.result(timeout=15), 204)
        counts(33, 0)
        matches = re.findall(r"^fixture wake ([0-9a-f]{32}) (\d+)$", logs(before), re.MULTILINE)
        self.assertEqual(len(matches), 1)
        generation, deadline = matches[0]
        self.assertEqual(int(deadline), START)
        self.assertEqual(h.sql(
            "SELECT convert_from(generation, 'UTF8') FROM phalanx.maintenance_wake WHERE confirmed"), generation)

        precommit = startup(START)
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(wake, generation)
            at_commit()
            stop(precommit, "KILL", "137")
            with self.assertRaises(OSError):
                request.result(timeout=15)
        h.sql("""
            DROP TRIGGER fixture_precommit ON phalanx.report_finalizations;
            DROP FUNCTION phalanx.fixture_precommit();""")
        counts(33, 0)
        self.assertEqual(h.sql("SELECT drain_until_ms FROM phalanx.maintenance_wake"), str((START + 45) * 1000))

        committed = startup(START + 45, block_wake=True)
        counts(33, 0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(wake)
            eventually(lambda: "fixture blocked wake " in logs(committed), "successor did not reach the dispatcher")
            counts(1, 32)
            matches = re.findall(r"^fixture blocked wake ([0-9a-f]{32}) (\d+)$", logs(committed), re.MULTILINE)
            self.assertEqual(len(matches), 1)
            generation, deadline = matches[0]
            self.assertEqual(int(deadline), START + 45)
            self.assertEqual(h.sql(
                "SELECT convert_from(generation, 'UTF8') FROM phalanx.maintenance_wake "
                "WHERE NOT confirmed AND creator IS NOT NULL"), generation)
            stop(committed, "KILL", "137")
            with self.assertRaises(OSError):
                request.result(timeout=15)

        last = startup(START + 45)
        counts(1, 32)
        self.assertEqual(wake(), 204)
        counts(0, 33)
        self.assertEqual(wake(generation), 204)
        self.assertEqual(wake(), 204)
        counts(0, 33)
        self.assertEqual(h.sql("SELECT count(DISTINCT execution_id) FROM phalanx.reports"), "33")
        self.assertEqual(h.sql("SELECT count(*) FROM phalanx.maintenance_wake WHERE generation IS NOT NULL"), "0")
        self.assertNotIn("fixture wake ", logs(last))
        stop(last, "TERM", "0")
        print("External maintenance: TERM handed off interrupted work; KILL rolled back deferred COMMIT; "
              "KILL after commit left an unconfirmed successor; replacement sweep completed exactly 33 reports "
              "without ordinary API traffic", flush=True)
