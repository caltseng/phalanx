"""Conversion-preview acceptance against an explicitly supplied disposable PG17.

No client database adapter: application operations use the real Go HTTP process
and the unchanged Python APIClient. psql only provisions/inspects synthetic test
fixtures. Never select a live database for PHALANX_TEST_POSTGRES_DSN.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
import os
from pathlib import Path
from secrets import token_hex, token_urlsafe
import subprocess
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from phalanx.api_client import APIClient
from phalanx.transitions import item_branch
from test_bootstrap import OWNER, RUNNER, ServerFixture, digest
from timing import WAIT_SECONDS


class PostgresHTTPTest(ServerFixture, unittest.TestCase):
    def setUp(self):
        source = os.environ.get("PHALANX_TEST_POSTGRES_DSN")
        tools = [os.environ.get(name) for name in (
            "PHALANX_TEST_SERVER", "PHALANX_TEST_POSTGRES_ADMIN", "PHALANX_TEST_PSQL")]
        if not source or not all(tools):
            if os.environ.get("PHALANX_REQUIRE_POSTGRES_TESTS") == "1":
                self.fail("Explicit disposable PostgreSQL DSN, native server/admin and psql are required")
            self.skipTest("Disposable PostgreSQL/native binaries not selected")
        self.admin, self.psql = tools[1:]
        parsed = urlsplit(source)
        if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            self.fail("HTTP conversion acceptance only uses an explicit loopback disposable cluster")
        self.control_environment = {
            key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
        self.control_environment.update(
            PGHOST=parsed.hostname, PGPORT=str(parsed.port or 5432),
            PGUSER=unquote(parsed.username or ""), PGPASSWORD=unquote(parsed.password or ""),
            PGDATABASE=parsed.path.lstrip("/"),
            PGSSLMODE=parse_qs(parsed.query).get("sslmode", ["verify-full"])[0])
        self.database = "phalanx_pg03_http_" + token_hex(8)
        self.sql(f'CREATE DATABASE "{self.database}" TEMPLATE template0 ENCODING \'UTF8\'',
                 control=True)
        self.addCleanup(self.sql, f'DROP DATABASE "{self.database}" WITH (FORCE)', control=True)
        self.dsn = urlunsplit(parsed._replace(path="/" + self.database))
        env = {key: value for key, value in os.environ.items() if not key.startswith("PHALANX_")}
        env.update(PHALANX_STORAGE="postgres", PHALANX_POSTGRES_DSN=self.dsn)
        completed = subprocess.run([self.admin, "initialize"], env=env, capture_output=True,
                                   timeout=WAIT_SECONDS)
        self.assertEqual(completed.returncode, 0, "Native disposable PostgreSQL initialize failed")
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.start_pair()
        self.clients = [APIClient(url, OWNER, timeout=WAIT_SECONDS) for url in self.urls]
        self.clients[0].call("/v1/repositories", {"id": "repo", "remote": "https://github.com/e/r.git"})
        self.captain = self.clients[0].call("/v1/captains", {
            "session_ref": "pg03-synthetic", "charter_revision": "test",
            "pickup": {"repositories": {"repo": None}}})

    def sql(self, statement, *, control=False):
        env = dict(self.control_environment)
        if not control:
            env["PGDATABASE"] = self.database
        result = subprocess.run([self.psql, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
                                input=statement, text=True, capture_output=True,
                                env=env, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, "Synthetic PostgreSQL fixture statement failed")
        return result.stdout.strip()

    def start_pair(self):
        self.servers, self.urls = [], []
        for number in range(2):
            server = self.start_server(
                self.root / f"unused-local-{number}.sqlite3", PHALANX_DB="",
                PHALANX_STORAGE="postgres", PHALANX_POSTGRES_DSN=self.dsn,
                PHALANX_PG_MAX_CONNECTIONS="8")
            self.servers.append(server)
            self.urls.append(self.url)

    def wire(self, process, route, body=None, *, token=OWNER, method=None, key=None):
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        request = Request(self.urls[process] + route, headers=headers, method=method,
                          data=None if body is None else json.dumps(body).encode())
        try:
            response = urlopen(request, timeout=WAIT_SECONDS)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.read()

    def race(self, route, bodies, **options):
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.wire, index, route, body, **options)
                       for index, body in enumerate(bodies)]
            return [future.result() for future in futures]

    def test_two_process_receipts_capacity_fences_and_restart_finalization(self):
        payload = {"repository_id": "repo", "goal": "Receipt\u0000🚀", "target": "report"}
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

        markdown = "# Durable\u0000🚀\n"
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
        self.assertEqual(self.sql("SELECT encode(response_json,'hex') FROM phalanx.request_receipts "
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
        self.assertEqual(self.sql("SELECT encode(response_json,'hex') FROM phalanx.request_receipts "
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
                            "updated_at": "2026-01-01T00:00:00Z"}], "has_more": False}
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
                                      "draft": mode == "draft", "head_ref": item_branch(item_id),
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
