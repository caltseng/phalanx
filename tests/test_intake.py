import json
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen


from fixtures import (
    OWNER, RUNNER, WAIT_SECONDS, SharedServerFixture, claim_stage, connect, digest, encode,
    run_cli, write_transaction,
)


LEASE = "x" * 32
REMOTE = "https://github.com/example/project.git"
# The Go server's canonical intake defaults, as fingerprinted in request receipts.
INTAKE_DEFAULTS = {"target": "checked_in", "context_links": [], "acceptance_criteria": [],
                   "target_branch": None, "priority": "normal", "label": None, "dependencies": [],
                   "publication_mode": "ready"}


class IntakeTest(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()

    def submit(self, path, body, *, token=OWNER, key=None):
        headers = {}
        if key:
            headers["Idempotency-Key"] = key
        status, response = self.request(path, token, body, headers)
        if isinstance(response, dict) and "writer" in response:
            response = {key: value for key, value in response.items()
                        if key not in {"writer", "item_id"}}
        return status, response

    def create(self, target="report"):
        self.assertEqual(self.submit("/v1/repositories", {"id": "example", "remote": REMOTE})[0], 200)
        body = {"repository_id": "example", "goal": "Review the project", "target": target}
        status, item = self.submit("/v1/items", body, key="first")
        self.assertEqual(status, 201, item)
        base = f"/v1/items/{item['id']}"
        execution = f"{base}/executions/{item['execution']['id']}"
        return item, body, base, execution

    def claim(self, item, execution):
        claim = claim_stage(self, item["id"], LEASE)
        updated = claim["execution"]
        return {"expected_version": updated["version"], "attempt_id": claim["attempt_id"],
                "stage": updated["state"]["stage"], "outcome": "succeeded"}

    def test_title_metadata_is_owner_only_fenced_and_does_not_change_active_or_closed_work(self):
        item, _, base, execution = self.create()
        self.claim(item, execution)
        route = base + "/title"
        self.assertEqual(self.get(route, OWNER)[1]["revision"], 0)
        before = self.get(base, OWNER)[1]
        with connect(self.path) as db:
            attempts = list(map(tuple, db.execute("SELECT * FROM attempts")))
            writers = list(map(tuple, db.execute("SELECT * FROM writers")))
            history = list(map(tuple, db.execute("SELECT * FROM transition_history")))
        title = {"expected_revision": 0, "title": "Require independent review before auto-merging PRs"}
        headers = {"Idempotency-Key": "rename"}
        for token, status in ((None, 401), (RUNNER, 403), (LEASE, 403)):
            self.assertEqual(self.request(route, token, title, headers, method="PUT")[0], status)
        self.assertEqual(self.request(route, OWNER, title, headers | {"Origin": "null"},
                                      method="PUT")[0], 403)
        saved = self.request(route, OWNER, title, headers, method="PUT")
        self.assertEqual(saved[0], 200, saved)
        self.assertEqual((saved[1]["title"], saved[1]["revision"], saved[1]["changed_by"]),
                         (title["title"], 1, "owner"))
        self.assertEqual(self.request(route, OWNER, title, headers, method="PUT"), saved)
        self.assertEqual(self.request(route, OWNER, title, {"Idempotency-Key": "stale"},
                                      method="PUT")[0], 409)
        self.assertEqual(self.get(base, OWNER)[1], before)
        with connect(self.path) as db:
            self.assertEqual(list(map(tuple, db.execute("SELECT * FROM attempts"))), attempts)
            self.assertEqual(list(map(tuple, db.execute("SELECT * FROM writers"))), writers)
            self.assertEqual(list(map(tuple, db.execute("SELECT * FROM transition_history"))), history)
        for invalid in ("", " ", "two\nlines", "x" * 201):
            self.assertEqual(self.request(route, OWNER, dict(title, title=invalid),
                                          headers, method="PUT")[0], 422)
        # Complete real report stages without replacing or interrupting the open attempt.
        with connect(self.path) as db:
            attempt_id = db.execute("SELECT id FROM attempts WHERE ended_at IS NULL").fetchone()[0]
        state = before["execution"]
        draft = "A completed report."
        from hashlib import sha256
        revision = sha256(draft.encode()).hexdigest()
        for stage, evidence in (
            ("report_drafting", {"report_markdown": draft}),
            ("report_review", {"report_revision": revision}),
            ("report_storage", {"report_revision": revision}),
        ):
            payload = {"expected_version": state["version"], "attempt_id": attempt_id, "stage": stage,
                       "outcome": "succeeded", **evidence}
            status, state = self.request(execution + "/result", LEASE, payload)
            self.assertEqual(status, 200, state)
            with connect(self.path) as db:
                attempt = db.execute("SELECT id FROM attempts WHERE ended_at IS NULL").fetchone()
                attempt_id = attempt["id"] if attempt else None
        closed = self.get(base, OWNER)[1]
        self.assertEqual(closed["execution"]["state"]["status"], "completed")
        cleared = self.request(route, OWNER, {"expected_revision": 1, "title": None},
                               {"Idempotency-Key": "clear"}, method="PUT")
        self.assertEqual((cleared[0], cleared[1]["revision"], cleared[1]["title"]), (200, 2, None))
        self.assertEqual(self.get(base, OWNER)[1], closed)
        with connect(self.path) as db:
            audit = list(db.execute("SELECT title, changed_by FROM item_titles ORDER BY revision"))
            self.assertEqual([tuple(row) for row in audit], [(title["title"], "owner"), (None, "owner")])

    def test_busy_store_returns_retryable_503(self):
        item, body, _, _ = self.create()
        request = Request(self.url + "/v1/items", data=json.dumps(body).encode("utf-8"), method="POST",
                          headers={"Authorization": f"Bearer {OWNER}", "Content-Type": "application/json",
                                   "Idempotency-Key": "first"})
        with connect(self.path) as db:
            db.execute("BEGIN EXCLUSIVE")
            with self.assertRaises(HTTPError) as caught:
                urlopen(request, timeout=30)
            db.execute("ROLLBACK")
        with caught.exception as response:
            self.assertEqual(response.code, 503)
            self.assertEqual(response.headers["Retry-After"], "1")
            self.assertIn("retry", json.load(response)["detail"])
        with urlopen(request, timeout=30) as response:
            self.assertEqual((response.code, json.load(response)), (201, item))
        # A permanent store error must stay a 500 rather than look retryable.
        with connect(self.path) as db:
            db.execute("ALTER TABLE work_items RENAME TO work_items_gone")
        with self.assertRaises(HTTPError) as caught:
            urlopen(Request(self.url + f"/v1/items/{item['id']}",
                            headers={"Authorization": f"Bearer {OWNER}"}), timeout=30)
        with caught.exception as response:
            self.assertEqual(response.code, 500)

    def test_intake_restart_idempotency_auth_and_cli(self):
        self.assertEqual(self.submit("/v1/repositories", {"id": "example", "remote": REMOTE},
                                     token=RUNNER)[0], 403)
        item, body, base, execution = self.create()
        self.assertEqual(self.get(base)[0], 401)
        self.assertEqual(self.get(base, RUNNER), (200, item))
        self.assertEqual(self.submit("/v1/items", body, token=RUNNER, key="first")[0], 403)
        self.assertEqual(self.get(execution + "/timeline", OWNER)[1][0]["event"], "intake")

        self.stop_server(self.server)
        self.server = self.start_server(self.path)
        self.assertEqual(self.submit("/v1/items", body, key="first"), (201, item))
        self.assertEqual(self.submit("/v1/items", dict(body, goal="Changed"), key="first")[0], 409)
        for command in (["inspect", item["id"]],
                        ["intake", "example", "Review the project", "--target", "report",
                         "--key", "first"]):
            cli = run_cli(
                ["--api-url", self.url, *command],
                env={"PHALANX_OWNER_TOKEN": OWNER},
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertEqual(json.loads(cli.stdout), item)

    def test_label_cli_intake_steering_and_clear(self):
        self.create()
        command = ["--api-url", self.url, "intake",
                   "example", "Grouped report", "--target", "report", "--label", "PH-29a"]
        cli = run_cli(command, env={"PHALANX_OWNER_TOKEN": OWNER})
        self.assertEqual(cli.returncode, 0, cli.stderr)
        item = json.loads(cli.stdout)
        self.assertEqual(item["label"], "PH-29a")
        route = f"/v1/items/{item['id']}/executions/{item['execution']['id']}"
        for label in ("wave.2", None):
            status, item = self.request(route, OWNER, {
                "expected_version": item["execution"]["version"], "label": label,
            }, method="PATCH")
            self.assertEqual(status, 200, item)
            self.assertEqual(item.get("label"), label)
        status, _ = self.request(route, OWNER, {
            "expected_version": item["execution"]["version"], "label": "bad label",
        }, method="PATCH")
        self.assertEqual(status, 422)

    def test_pr_intake_defaults_to_checked_in_and_keeps_explicit_targets(self):
        self.assertEqual(self.submit("/v1/repositories", {"id": "example", "remote": REMOTE})[0], 200)
        status, item = self.submit("/v1/items", {"repository_id": "example", "goal": "Fix the bug"})
        self.assertEqual(status, 201, item)
        self.assertEqual((item["target"], item["execution"]["state"]["target"]),
                         ("checked_in", "checked_in"))
        for extra, target in (([], "checked_in"), (["--target", "ready_for_check_in"], "ready_for_check_in"),
                              (["--target", "report"], "report")):
            with self.subTest(target=target):
                cli = run_cli(
                    ["--api-url", self.url,
                     "intake", "example", "Fix the bug", *extra],
                    env={"PHALANX_OWNER_TOKEN": OWNER},
                )
                self.assertEqual(cli.returncode, 0, cli.stderr)
                self.assertEqual(json.loads(cli.stdout)["execution"]["state"]["target"], target)

    def test_receipt_fingerprints_the_complete_validated_intake(self):
        item, body, _, _ = self.create(target="ready_for_check_in")
        expected = {**INTAKE_DEFAULTS, **body}
        with connect(self.path, mode="ro") as db:
            stored, = db.execute("SELECT request_digest FROM request_receipts WHERE idempotency_key='first'"
                                 ).fetchone()
        self.assertEqual(stored, digest(encode({**expected, "runner_affinity": None})))
        self.assertEqual(self.submit("/v1/items", body, key="first"), (201, item))
        self.assertEqual(self.submit("/v1/items", dict(body, publication_mode="ready"), key="first"), (201, item))
        self.assertEqual(self.submit("/v1/items", dict(body, publication_mode="draft"), key="first")[0], 409)

    def test_retired_null_and_exact_current_receipts_replay_without_rewriting_history(self):
        item, body, _, _ = self.create()
        canonical = {**INTAKE_DEFAULTS, **body}
        response_json = encode(item)
        for previous in (canonical, {**canonical, "runner_affinity": None}):
            with self.subTest(previous=previous):
                request_digest = digest(encode(previous))
                with write_transaction(self.path) as db:
                    db.execute("INSERT OR REPLACE INTO request_receipts VALUES (?, ?, ?, ?)",
                               ("intake", "previous", request_digest, response_json))
                with connect(self.path, mode="ro") as db:
                    before = list(db.iterdump())
                self.assertEqual(self.submit("/v1/items", body, key="previous"), (201, item))
                self.assertEqual(self.submit("/v1/items", dict(body, goal="Changed"),
                                             key="previous")[0], 409)
                with connect(self.path, mode="ro") as db:
                    self.assertEqual(list(db.iterdump()), before)
                    self.assertEqual(db.execute("SELECT count(*) FROM work_items").fetchone()[0], 1)

    def test_unproven_legacy_receipts_and_invalid_payloads_stay_rejected(self):
        item, body, _, _ = self.create()
        canonical = {**INTAKE_DEFAULTS, **body}
        for previous in (
            {**canonical, "runner_affinity": "different-runner"},
            {**canonical, "unknown": None},
            {**canonical, "runner_affinity": None, "unknown": None},
            {"unverifiable": "request"},
        ):
            with self.subTest(previous=previous):
                with write_transaction(self.path) as db:
                    db.execute("INSERT INTO request_receipts VALUES (?, ?, ?, ?)",
                               ("intake", "unproven", digest(encode(previous)), encode(item)))
                with connect(self.path, mode="ro") as db:
                    before = list(db.iterdump())
                self.assertEqual(self.submit("/v1/items", body, key="unproven")[0], 409)
                with connect(self.path, mode="ro") as db:
                    self.assertEqual(list(db.iterdump()), before)
                with write_transaction(self.path) as db:
                    db.execute("DELETE FROM request_receipts WHERE idempotency_key='unproven'")
        for extra in ({"runner_affinity": None}, {"runner_affinity": "different-runner"},
                      {"unknown": None}, {"goal": ""}):
            with self.subTest(extra=extra):
                for key in ("first", "invalid-new"):
                    self.assertEqual(self.submit("/v1/items", {**body, **extra}, key=key)[0], 422)
        with connect(self.path, mode="ro") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM work_items").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM request_receipts").fetchone()[0], 1)

    def test_retired_null_receipt_does_not_bypass_auth(self):
        item, body, _, _ = self.create()
        self.claim(item, item["execution"])
        for token, expected in ((None, 401), (RUNNER, 403), (LEASE, 403)):
            self.assertEqual(self.submit("/v1/items", body, token=token, key="first")[0], expected)
        self.assertEqual(self.request("/v1/items", OWNER, body,
                                     {"Idempotency-Key": "first", "Origin": "null"})[0], 403)

    def test_cli_cancel_uses_current_execution_and_version(self):
        item, _, base, execution = self.create()
        replacements = []
        for i in range(2):
            status, replacement = self.submit("/v1/items", {
                "repository_id": "example", "goal": f"Replacement {i}",
            }, key=f"replacement-{i}")
            self.assertEqual(status, 201, replacement)
            replacements.append(replacement["id"])

        def cancel():
            return run_cli(
                ["--api-url", self.url, "cancel", item["id"],
                 "--reason", "Plan v2", "--reason-category", "superseded",
                 "--superseded-by", replacements[0], "--superseded-by", replacements[1]],
                env={"PHALANX_OWNER_TOKEN": OWNER},
            )

        cli = cancel()
        self.assertEqual(cli.returncode, 0, cli.stderr)
        cancelled = json.loads(cli.stdout)
        self.assertEqual(cancelled["id"], item["execution"]["id"])
        self.assertGreater(cancelled["version"], item["execution"]["version"])
        events = self.get(execution + "/timeline", OWNER)[1]
        self.assertEqual(sum(event["event"] == "cancel" for event in events), 1)
        self.assertEqual(next(event for event in events if event["event"] == "cancel")["details"],
                         {"reason": "Plan v2", "reason_category": "superseded", "superseded_by": replacements})
        status, board = self.get(f"/v1/operator/items/{item['id']}", OWNER)
        self.assertEqual(status, 200, board)
        self.assertEqual(board["item"]["cancellation"], {
            "reason": "Plan v2", "reason_category": "superseded",
            "superseded_by": [{"item_id": ident, "title": f"Replacement {i}"} for i, ident in enumerate(replacements)],
        })
        again = cancel()
        self.assertEqual(again.returncode, 1)
        self.assertIn("HTTP 409", again.stderr)

    def test_wrong_repo_intake_repair_reuses_receipt_and_only_retires_inspected_work(self):
        wrong, _, _, timeline = self.create(target="checked_in")
        self.assertEqual(self.submit("/v1/repositories", {
            "id": "correct", "remote": "https://github.com/example/correct.git"})[0], 200)
        context = "Canonical issue: https://github.com/example/correct/issues/42"
        intended = {"repository_id": "correct", "goal": "Fix issue #42", "context_links": [context]}
        self.assertEqual(self.submit("/v1/items", intended, key="first")[0], 409)
        status, repaired = self.submit("/v1/items", intended, key="repair-correct-42")
        self.assertEqual(status, 201)
        self.assertEqual(self.submit("/v1/items", intended, key="repair-correct-42"), (201, repaired))
        prior = wrong["execution"]
        reason = f"{context}; duplicate of {repaired['id']}; no attempt or native writer launched"

        def retire(item, version):
            return run_cli(["--api-url", self.url, "cancel", item["id"], "--execution", item["execution"]["id"],
                            "--version", str(version), "--repair-retirement", "--reason", reason],
                           env={"PHALANX_OWNER_TOKEN": OWNER})

        _, now_active = self.submit("/v1/items", {"repository_id": "example", "goal": "Other alleged duplicate"},
                                    key="other-alleged-duplicate")
        self.claim(now_active, now_active["execution"]["id"])
        stale = retire(now_active, now_active["execution"]["version"])
        self.assertEqual(stale.returncode, 1)
        self.assertIn("HTTP 409", stale.stderr)
        self.assertEqual(self.get(f"/v1/items/{now_active['id']}", OWNER)[1]["execution"]["state"]["status"],
                         "running")
        dependency = {"upstream_id": wrong["id"], "milestone": "checked_in"}
        status, dependent = self.submit("/v1/items", {"repository_id": "correct", "goal": "Dependent",
                                                      "dependencies": [dependency]})
        self.assertEqual(status, 201)
        stranded = retire(wrong, prior["version"])
        self.assertEqual(stranded.returncode, 1)
        self.assertIn("would strand prerequisite", stranded.stderr)
        dependency_execution = dependent["execution"]
        route = f"/v1/items/{dependent['id']}/executions/{dependency_execution['id']}"
        status, _ = self.request(route, OWNER, {
            "expected_version": dependency_execution["version"],
            "dependencies": [{**dependency, "upstream_id": repaired["id"]}]}, method="PATCH")
        self.assertEqual(status, 200)
        cancelled = retire(wrong, prior["version"])
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
        self.assertEqual(json.loads(cancelled.stdout)["state"]["status"], "cancelled")
        self.assertEqual(json.loads(retire(wrong, prior["version"]).stdout), json.loads(cancelled.stdout))
        events = self.get(timeline + "/timeline", OWNER)[1]
        self.assertEqual([event["details"]["reason"] for event in events if event["event"] == "cancel"], [reason])
        self.assertTrue(next(event["details"]["repair_retirement"] for event in events if event["event"] == "cancel"))
        status, rejection = self.submit("/v1/items", {"repository_id": "correct", "goal": "New dependent",
                                                       "dependencies": [dependency]})
        self.assertEqual(status, 409)
        self.assertIn("retired after intake repair", json.dumps(rejection))
        self.assertEqual(self.get(f"/v1/items/{repaired['id']}", OWNER)[1]["execution"], repaired["execution"])

    def test_repair_retirement_ignores_cancelled_but_not_queued_dependents(self):
        upstream, _, base, execution = self.create(target="checked_in")
        dependency = {"upstream_id": upstream["id"], "milestone": "checked_in"}
        status, dependent = self.submit("/v1/items", {
            "repository_id": "example", "goal": "Dependent", "dependencies": [dependency]})
        self.assertEqual(status, 201, dependent)
        retirement = {"expected_version": upstream["execution"]["version"],
                      "reason": "Verified redundant intake", "repair_retirement": True}
        status, rejection = self.submit(execution + "/cancel", retirement)
        self.assertEqual(status, 409, rejection)
        self.assertIn("would strand prerequisite", json.dumps(rejection))
        self.assertEqual(self.get(base, OWNER)[1]["execution"], upstream["execution"])

        current = dependent["execution"]
        route = f"/v1/items/{dependent['id']}/executions/{current['id']}"
        status, cancelled = self.submit(route + "/cancel", {
            "expected_version": current["version"], "reason": "Dependent is no longer needed"})
        self.assertEqual(status, 200, cancelled)
        self.assertEqual(cancelled["state"]["status"], "cancelled")
        status, retired = self.submit(execution + "/cancel", retirement)
        self.assertEqual(status, 200, retired)
        self.assertEqual(retired["state"]["status"], "cancelled")
        self.assertTrue(retired["state"]["repair_retired"])
        self.assertIsNotNone(retired["state"]["final_output"])
        self.assertEqual(self.get(f"/v1/items/{dependent['id']}", OWNER)[1]["execution"], cancelled)
        with connect(self.path, mode="ro") as db:
            self.assertEqual(db.execute(
                "SELECT upstream_id FROM work_dependencies WHERE item_id=?", (dependent["id"],)
            ).fetchone()[0], upstream["id"])

    def test_report_review_loop_and_verified_output_survive_restart(self):
        item, _, base, route = self.create()
        path = route + "/result"
        claim = self.claim(item, item["execution"])
        self.assertEqual(self.submit(path, claim, token=LEASE)[0], 409)
        body = dict(claim, report_markdown="# Draft 1\n")
        self.assertEqual(self.submit(path, body, token=OWNER)[0], 403)
        self.assertEqual(self.submit(path, body, token="z" * 32)[0], 401)
        self.assertEqual(self.submit(path, dict(body, stage="report_review"),
                                     token=LEASE)[0], 409)
        status, reviewing = self.submit(path, body, token=LEASE, key="draft")
        self.assertEqual(status, 200, reviewing)
        revision = reviewing["state"]["report_draft"]
        self.assertEqual(self.get(route + "/drafts/" + revision, RUNNER), (200, "# Draft 1\n"))
        self.assertEqual(self.submit(path, body, token=LEASE)[0], 409)
        self.assertEqual(self.submit(path, body, token=LEASE, key="draft"), (200, reviewing))

        claim = self.claim(item, reviewing)
        bad_review = dict(claim, report_revision="0" * 64)
        self.assertEqual(self.submit(path, bad_review, token=LEASE)[0], 409)
        status, redraft = self.submit(path, dict(claim, outcome="changes_required", report_revision=revision),
                                     token=LEASE)
        self.assertEqual(status, 200, redraft)
        self.assertEqual(redraft["state"]["stage"], "report_drafting")
        claim = self.claim(item, redraft)
        status, reviewing = self.submit(path, dict(claim, report_markdown="# Final\n"),
                                       token=LEASE)
        self.assertEqual(status, 200, reviewing)
        revision = reviewing["state"]["report_draft"]
        claim = self.claim(item, reviewing)
        status, storage = self.submit(path, dict(claim, report_revision=revision), token=LEASE)
        self.assertEqual(status, 200, storage)
        claim = self.claim(item, storage)
        self.assertEqual(self.submit(path, claim, token=LEASE)[0], 409)
        self.assertEqual(self.get(route + "/report", OWNER)[0], 404)
        # Reconcile a matching artifact already present from an interrupted write.
        with write_transaction(self.path) as db:
            db.execute("INSERT INTO reports VALUES (?, ?)", (storage["id"], "# Final\n"))
            db.execute("""CREATE TRIGGER no_duplicate_report BEFORE INSERT ON reports
                          BEGIN SELECT RAISE(ABORT, 'duplicate report write'); END""")
        status, complete = self.submit(path, dict(claim, report_revision=revision), token=LEASE)
        self.assertEqual(status, 200, complete)
        self.assertEqual(complete["state"]["status"], "completed")
        self.stop_server(self.server)
        self.server = self.start_server(self.path)
        self.assertEqual(self.get(base, OWNER)[1]["execution"], complete)
        self.assertEqual(self.get(complete["state"]["final_output"]["reference"], OWNER), (200, "# Final\n"))

    def test_pr_result_rejects_fabricated_provider_evidence_and_stale_fence(self):
        item, _, base, route = self.create("ready_for_check_in")
        path = route + "/result"
        claim = self.claim(item, item["execution"])
        with write_transaction(self.path) as db:
            db.execute("UPDATE writers SET attempt_id=NULL")
        body = dict(claim, candidate="abc")
        self.assertEqual(self.submit(path, body, token=LEASE)[0], 409)
        with write_transaction(self.path) as db:
            db.execute("UPDATE writers SET attempt_id=?", (claim["attempt_id"],))
        status, publication = self.submit(path, body, token=LEASE)
        self.assertEqual(status, 200, publication)
        claim = self.claim(item, publication)
        fake_pr = {"url": "https://github.com/example/project/pull/1", "draft": True,
                   "revision": {"head": "abc", "base": "def"}}
        self.assertEqual(self.submit(path, dict(claim, pr=fake_pr), token=LEASE)[0], 422)
        self.assertEqual(self.submit(path, claim, token=LEASE)[0], 409)
        active = self.get(base, OWNER)[1]["execution"]["state"]
        self.assertEqual(active["status"], "running")
        self.assertIsNone(active["primary_pr"])
        self.assertIsNone(active["final_output"])

    def test_cancel_active_rerun_and_preserve_history(self):
        item, _, base, route = self.create()
        claim = self.claim(item, item["execution"])
        cancellation = {"expected_version": claim["expected_version"], "reason": "Scope changed"}
        self.assertEqual(self.submit(route + "/cancel", cancellation, token=RUNNER)[0], 403)
        status, stopping = self.submit(route + "/cancel", cancellation, key="cancel")
        self.assertEqual(status, 200, stopping)
        self.assertEqual(stopping["state"]["stopping"], "cancelled")
        self.assertIsNone(stopping["state"]["final_output"])
        self.assertEqual(self.submit(route + "/cancel", cancellation, key="cancel"), (200, stopping))
        self.assertEqual(self.submit(route + "/result", dict(claim, report_markdown="# Late"),
                                     token=LEASE)[0], 409)
        stop = {field: claim[field] for field in ("attempt_id", "stage")}
        stop["expected_version"] = stopping["version"]
        status, cancelled = self.submit(route + "/stop-confirmed", stop, token=LEASE)
        self.assertEqual(status, 200, cancelled)
        self.assertEqual(cancelled["state"]["status"], "cancelled")
        report = self.get(route + "/report", RUNNER)
        self.assertEqual(report[0], 200)
        self.assertIn("Scope changed", report[1])
        rerun = {"expected_version": cancelled["version"], "target": "report"}
        status, replacement = self.submit(route + "/rerun", rerun, key="rerun")
        self.assertEqual(status, 200, replacement)
        self.assertEqual(self.submit(route + "/rerun", rerun, key="rerun"), (200, replacement))
        self.assertEqual(replacement["previous_id"], cancelled["id"])
        self.assertEqual(self.get(base + "/executions", OWNER)[1], [cancelled, replacement])
        self.assertEqual([event["event"] for event in self.get(route + "/timeline", OWNER)[1]],
                         ["intake", "claim", "cancel", "stop_confirmed", "finalize"])
        self.assertEqual(self.submit(route + "/rerun", rerun)[0], 409)
        following = claim_stage(self, item["id"], "y" * 32)
        self.assertEqual(following["execution"]["id"], replacement["id"])
        self.assertEqual(following["execution"]["state"]["stage"], "report_drafting")

    def test_cancel_before_first_claim(self):
        item, _, _, route = self.create()
        status, closed = self.submit(route + "/cancel", {"expected_version": 1, "reason": "Withdrawn"})
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"]["status"], "cancelled")
        self.assertIn("No stages claimed", self.get(route + "/report", OWNER)[1])
        self.assertEqual(self.get(f"/v1/operator/items/{item['id']}", OWNER)[1]["item"]["cancellation"],
                         {"reason": "Withdrawn"})

    def test_cancellation_backfills_only_explicit_legacy_replacements(self):
        item, _, _, route = self.create()
        references = []
        for i in range(2):
            status, other = self.submit("/v1/items", {
                "repository_id": "example", "goal": f"Related item {i}",
            }, key=f"related-{i}")
            self.assertEqual(status, 201, other)
            references.append(other["id"])
        for fields, expected in (({"reason_category": "superseded"}, 422),
                                 ({"superseded_by": [item["id"]]}, 409),
                                 ({"superseded_by": ["missing"]}, 404)):
            self.assertEqual(self.submit(route + "/cancel", {"expected_version": 1, "reason": "Test", **fields})[0],
                             expected)
        reason = f"Superseded by {references[0]}. See also {references[1]}."
        self.assertEqual(self.submit(route + "/cancel", {"expected_version": 1, "reason": reason})[0], 200)
        summary = self.get(f"/v1/operator/items/{item['id']}", OWNER)[1]["item"]
        self.assertEqual(summary["cancellation"], {
            "reason": reason, "reason_category": "superseded",
            "superseded_by": [{"item_id": references[0], "title": "Related item 0"}],
        })

    def test_legacy_restructure_resolves_abbreviated_targets_but_not_dependencies(self):
        item, _, _, route = self.create()
        references = []
        for i in range(3):
            status, other = self.submit("/v1/items", {
                "repository_id": "example", "goal": f"Plan item {i}",
            }, key=f"plan-{i}")
            self.assertEqual(status, 201, other)
            references.append(other["id"])
        group = "owner-directed plan v2 restructuring for parallelism"
        reason = (f"Superseded before launch by {group} (chat 1234abcd): replaced by framework F + "
                  f"overview O ({references[0][:8]}), detail D {references[1][:8]}, "
                  f"now after unrelated dependency {references[2][:8]}. All acceptance criteria carried forward.")
        self.assertEqual(self.submit(route + "/cancel", {"expected_version": 1, "reason": reason})[0], 200)
        summary = self.get(f"/v1/operator/items/{item['id']}", OWNER)[1]["item"]
        self.assertEqual(summary["cancellation"], {
            "reason": reason, "reason_category": "superseded", "group_reason": group,
            "superseded_by": [{"item_id": ident, "title": f"Plan item {i}"} for i, ident in enumerate(references[:2])],
        })
        other = references[2]
        execution = self.get(f"/v1/items/{other}", OWNER)[1]["execution"]["id"]
        dependency = f"Superseded before launch: re-filed with an added dependency on item {references[0]}."
        self.assertEqual(self.submit(f"/v1/items/{other}/executions/{execution}/cancel",
                                     {"expected_version": 1, "reason": dependency + " token=example-value"})[0], 200)
        summary = self.get(f"/v1/operator/items/{other}", OWNER)[1]["item"]
        self.assertEqual(summary["cancellation"], {"reason": dependency + " [redacted]"})

    def test_legacy_verified_duplicates_link_the_named_item_even_if_it_was_cancelled(self):
        canonical, _, _, canonical_route = self.create()
        self.assertEqual(self.submit(canonical_route + "/cancel", {"expected_version": 1, "reason": "Replanned"})[0],
                         200)
        templates = ("Verified never-launched duplicate of owner-admitted{}, which retains the work.",
                     "Verified never-launched narrower duplicate absorbed by owner-admitted final adoption{}; "
                     "original criteria preserved.")
        for i, template in enumerate(templates):
            status, duplicate = self.submit("/v1/items", {
                "repository_id": "example", "goal": f"Duplicate {i}",
            }, key=f"duplicate-{i}")
            self.assertEqual(status, 201, duplicate)
            ident, execution = duplicate["id"], duplicate["execution"]["id"]
            reason = template.format(canonical["id"])
            self.assertEqual(self.submit(f"/v1/items/{ident}/executions/{execution}/cancel",
                                         {"expected_version": 1, "reason": reason})[0], 200)
            summary = self.get(f"/v1/operator/items/{ident}", OWNER)[1]["item"]
            self.assertEqual(summary["cancellation"], {
                "reason": reason, "reason_category": "duplicate",
                "superseded_by": [{"item_id": canonical["id"], "title": "Review the project"}],
            })

    def test_legacy_restructure_never_resolves_a_redacted_value_as_a_replacement(self):
        first, _, _, first_route = self.create()
        item, _, _, route = self.create()
        references = []
        for i in range(2):
            status, other = self.submit("/v1/items", {
                "repository_id": "example", "goal": f"Plan item {i}",
            }, key=f"privacy-{i}")
            self.assertEqual(status, 201, other)
            references.append(other["id"])
        group = "owner-directed plan v2 restructuring for parallelism"
        for i, separator in enumerate((" ", "\t", "\u00a0")):
            with self.subTest(separator=separator):
                item, route = first, first_route
                if i:
                    status, item = self.submit("/v1/items", {
                        "repository_id": "example", "goal": f"Superseded item {i}",
                    }, key=f"privacy-cancelled-{i}")
                    self.assertEqual(status, 201, item)
                    route = f"/v1/items/{item['id']}/executions/{item['execution']['id']}"
                reason = (f"Superseded before launch by {group} (chat 1234abcd): replaced by "
                          f"overview O ({references[0][:8]}), Authorization: Bearer{separator}{references[1][:8]}. "
                          "All acceptance criteria carried forward.")
                self.assertEqual(self.submit(route + "/cancel", {"expected_version": 1, "reason": reason})[0], 200)
                summary = self.get(f"/v1/operator/items/{item['id']}", OWNER)[1]["item"]["cancellation"]
                self.assertNotIn(references[1][:8], summary["reason"])
                self.assertIn("[redacted]", summary["reason"])
                self.assertEqual(summary["superseded_by"], [{"item_id": references[0], "title": "Plan item 0"}])

    def test_keyed_cancel_replays_the_finalized_response(self):
        _, _, _, route = self.create()
        body = {"expected_version": 1, "reason": "Withdrawn"}
        status, closed = self.submit(route + "/cancel", body, key="cancel")
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"]["status"], "cancelled")
        self.assertIsNotNone(closed["state"]["final_output"])
        for _ in range(2):
            self.assertEqual(self.submit(route + "/cancel", body, key="cancel"), (200, closed))
    def test_input_wait_reply_survives_restart_and_queues_same_stage_once(self):
        item, _, _, route = self.create()
        claim = self.claim(item, item["execution"])
        question = {"prompt": "Which scope?", "options": ["Current", "Expanded"],
                    "proposed_default": "Current", "handoff": "Draft is in notes.md"}
        result = dict(claim, outcome="needs_input")
        self.assertEqual(self.submit(route + "/result", result, token=LEASE)[0], 409)
        status, waiting = self.submit(route + "/result", dict(result, question=question),
                                      token=LEASE, key="wait")
        self.assertEqual(status, 200, waiting)
        self.assertEqual(waiting["state"]["status"], "waiting_for_input")
        with connect(self.path) as db:
            self.assertIsNotNone(db.execute("SELECT ended_at FROM attempts WHERE id=?",
                                            (claim["attempt_id"],)).fetchone()[0])

        self.stop_server(self.server)
        self.server = self.start_server(self.path)
        self.assertEqual(self.get("/v1/owner/inbox", RUNNER)[0], 403)
        self.assertEqual(self.get("/v1/owner/inbox")[0], 401)
        status, inbox = self.get("/v1/owner/inbox", OWNER)
        self.assertEqual(status, 200)
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0]["question"], question)
        self.assertEqual(inbox[0]["wait"]["trigger"], "owner reply")
        path = route + "/reply"
        answer = {"expected_version": waiting["version"], "answer": "Use current scope"}
        self.assertEqual(self.submit(path, answer, token=RUNNER, key="answer")[0], 403)
        self.assertEqual(self.submit(path, answer)[0], 422)
        self.assertEqual(self.submit(path, dict(answer, expected_version=claim["expected_version"]),
                                     key="stale")[0], 409)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.submit, path, answer, key="answer")
            replay = pool.submit(self.submit, path, answer, key="answer")
            status, queued = first.result()
            self.assertEqual(replay.result(), (status, queued))
        self.assertEqual(status, 200, queued)
        self.assertEqual(queued["version"], waiting["version"] + 1)
        self.assertEqual(queued["state"]["stage"], waiting["state"]["stage"])
        self.assertEqual(queued["state"]["status"], "queued")
        self.assertEqual(self.submit(path, answer, key="another")[0], 409)
        self.assertEqual(self.submit(path, dict(answer, answer="Expanded"), key="answer")[0], 409)
        self.assertEqual(self.get("/v1/owner/inbox", OWNER), (200, []))

        self.stop_server(self.server)
        self.server = self.start_server(self.path)
        cli = run_cli(
            ["--api-url", self.url, "reply", item["id"],
             waiting["id"], answer["answer"], "--version", str(waiting["version"]),
             "--key", "answer"],
            env={"PHALANX_OWNER_TOKEN": OWNER},
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout), queued)
        from fixtures import claim_stage

        resumed = claim_stage(self, item["id"], "y" * 32)
        self.assertEqual(resumed["execution"]["state"]["stage"], waiting["state"]["stage"])
        self.assertEqual(resumed["input_reply"], {
            "answer": answer["answer"], "actor": "owner", "answered_by": "owner",
            "wait_version": waiting["version"],
            "question": question,
        })
        self.assertEqual([entry["event"] for entry in self.get(route + "/timeline", OWNER)[1]],
                         ["intake", "claim", "result", "reply", "claim"])

    def test_captain_answered_reply_resumes_and_records_who_answered(self):
        item, _, _, route = self.create()
        claim = self.claim(item, item["execution"])
        question = {"prompt": "Which test runner?", "options": ["unittest", "pytest"],
                    "proposed_default": "unittest", "handoff": "Tests are drafted"}
        status, waiting = self.submit(route + "/result",
                                      dict(claim, outcome="needs_input", question=question),
                                      token=LEASE, key="wait")
        self.assertEqual(status, 200, waiting)
        self.assertIsNone(self.get(f"/v1/items/{item['id']}", OWNER)[1]["last_reply"])
        answer = {"expected_version": waiting["version"], "answer": "unittest"}
        self.assertEqual(self.submit(route + "/reply", dict(answer, answered_by="worker"),
                                     key="bad")[0], 422)
        cli = run_cli(
            ["--api-url", self.url, "reply", item["id"],
             waiting["id"], "unittest", "--version", str(waiting["version"]),
             "--key", "captain", "--answered-by", "captain"],
            env={"PHALANX_OWNER_TOKEN": OWNER},
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["state"]["status"], "queued")
        self.assertEqual(self.submit(route + "/reply", dict(answer, answered_by="captain"),
                                     key="captain")[1], json.loads(cli.stdout))
        reply = self.get(route + "/timeline", OWNER)[1][-1]
        self.assertEqual((reply["event"], reply["details"]["answered_by"]), ("reply", "captain"))
        board = self.get(f"/v1/operator/executions/{waiting['id']}/timeline", OWNER)[1]["events"][0]
        self.assertEqual((board["event"], board["answered_by"], board["reason"]),
                         ("reply", "captain", "Answered by captain"))
        last_reply = self.get(f"/v1/items/{item['id']}", OWNER)[1]["last_reply"]
        self.assertEqual((last_reply["answer"], last_reply["answered_by"]), ("unittest", "captain"))
        from fixtures import claim_stage

        resumed = claim_stage(self, item["id"], "y" * 32)
        self.assertEqual(resumed["execution"]["state"]["stage"], waiting["state"]["stage"])
        self.assertEqual(resumed["input_reply"], {
            "answer": "unittest", "actor": "owner", "answered_by": "captain",
            "wait_version": waiting["version"],
            "question": question,
        })


    def test_cancel_storage_error_rolls_back_and_recovers_after_restart(self):
        item, _, base, route = self.create()
        execution_id = item["execution"]["id"]
        with write_transaction(self.path) as db:
            # Fail after inserting the report, at the terminal timeline write.
            db.execute("""CREATE TRIGGER terminal_write_outage BEFORE INSERT ON transition_history
                          WHEN json_extract(NEW.state_json, '$.status') = 'cancelled'
                          BEGIN SELECT RAISE(ABORT, 'simulated outage'); END""")
        body = {"expected_version": 1, "reason": "Withdrawn during outage"}
        status, pending = self.submit(route + "/cancel", body, key="cancel")
        self.assertEqual(status, 200, pending)
        self.assertEqual(pending["state"]["pending_output"], "cancelled")
        self.assertEqual(pending["state"]["status"], "waiting_for_external")
        self.assertIsNone(pending["state"]["final_output"])
        self.assertEqual(self.get(route + "/report", OWNER)[0], 404)

        self.stop_server(self.server)
        with write_transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
            db.execute("DROP TRIGGER terminal_write_outage")
            db.execute("UPDATE report_finalizations SET due_at=0 WHERE execution_id=?", (execution_id,))
        self.server = self.start_server(self.path)
        # Background finalization runs on the server's schedule; poll generously.
        deadline = monotonic() + WAIT_SECONDS
        while monotonic() < deadline:
            closed = self.get(base, OWNER)[1]["execution"]
            if closed["state"]["status"] == "cancelled":
                break
            sleep(0.05)
        self.assertEqual(closed["state"]["status"], "cancelled")
        with connect(self.path, mode="ro") as db:
            receipt = db.execute(
                "SELECT response_json FROM request_receipts WHERE scope=? AND idempotency_key=?",
                (f"cancel:{item['id']}:{execution_id}", "cancel"),
            ).fetchone()[0]
        self.assertEqual(json.loads(receipt), pending)
        self.assertEqual(self.submit(route + "/cancel", body, key="cancel"),
                         (200, pending))
        self.assertEqual(self.get(base, OWNER)[1]["execution"], closed)
        self.assertIn("Withdrawn during outage", self.get(route + "/report", OWNER)[1])
        with connect(self.path, mode="ro") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reports").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM report_finalizations").fetchone()[0], 0)

    def test_failed_attempt_ends_and_stalled_storage_can_be_retried(self):
        item, _, _, route = self.create("checked_in")
        claim = self.claim(item, item["execution"])
        result = dict(claim, outcome="failed", wait={"reason": "Build unavailable", "trigger": "owner reply"})
        status, waiting = self.submit(route + "/result", result, token=LEASE)
        self.assertEqual(status, 200, waiting)
        body = {"expected_version": waiting["version"], "reason": "Build remains unavailable"}
        with write_transaction(self.path) as db:
            db.execute("INSERT INTO reports VALUES (?, ?)", (waiting["id"], "# Conflicting report"))
        self.assertEqual(self.submit(route + "/close-failure", body, token=RUNNER)[0], 403)
        status, pending = self.submit(route + "/close-failure", body)
        self.assertEqual(status, 200, pending)
        self.assertEqual(pending["state"]["pending_output"], "failed")
        for failures in range(2, 6):
            with write_transaction(self.path) as db:
                db.execute("UPDATE report_finalizations SET due_at=0 WHERE execution_id=?", (pending["id"],))
            deadline = monotonic() + WAIT_SECONDS
            while True:
                with connect(self.path, mode="ro") as db:
                    attempts = db.execute("SELECT failures FROM report_finalizations WHERE execution_id=?",
                                          (pending["id"],)).fetchone()[0]
                if attempts >= failures:
                    break
                self.assertLess(monotonic(), deadline)
                sleep(0.05)
        stalled = self.get(f"/v1/items/{item['id']}", OWNER)[1]["execution"]
        self.assertIn("stalled after 5 failures", stalled["state"]["wait"]["reason"])
        self.assertEqual(stalled["state"]["wait"]["trigger"], "owner retry finalization")
        self.assertIsNone(stalled["state"]["final_output"])
        self.assertEqual(self.get(f"/v1/items/{item['id']}", OWNER)[1]["execution"], stalled)

        with write_transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT markdown FROM reports").fetchone()[0], "# Conflicting report")
            self.assertEqual(db.execute("SELECT count(*) FROM attempts WHERE ended_at IS NULL").fetchone()[0], 0)
            db.execute("DELETE FROM reports WHERE execution_id=?", (pending["id"],))
        retry = {"expected_version": stalled["version"]}
        self.assertEqual(self.submit(route + "/retry-finalization", retry, token=RUNNER)[0], 403)
        status, closed = self.submit(route + "/retry-finalization", retry)
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"]["status"], "failed")
        report = self.get(route + "/report", OWNER)[1]
        for expected in ("# Failure report", "development (1)", "Build remains unavailable", "Next action"):
            self.assertIn(expected, report)
