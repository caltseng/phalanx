from argparse import Namespace
from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
import json
from secrets import token_urlsafe
import subprocess
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from phalanx import shift, work_cli
from phalanx.api_client import APIClient, APIError

from fixtures import (
    OWNER, RUNNER, ServerFixture, connect, digest, encode, initialize,
    run_cli, write_transaction,
)
from writer_fixtures import HEAD, MERGE, OTHER, PR_URL, WriterBase


STAGES = ["report_drafting", "report_review", "report_storage"]


class StoreBusyFixtureTest(unittest.TestCase):
    def test_retry_replays_only_an_explicit_store_busy_refusal_and_only_once(self):
        headers = Message()
        headers["Content-Type"] = "application/json"
        headers["Retry-After"] = "1"
        busy = b'{"detail":"SQLite store unavailable (SQLite store busy waiting for write admission); retry the same request"}'
        unknown = b'{"detail":"SQLite commit outcome unknown; reconcile state"}'
        for first, enabled, calls in ((busy, True, 2), (busy, False, 1), (unknown, True, 1)):
            with self.subTest(enabled=enabled, first=first):
                responses = [HTTPError(None, 503, "Unavailable", headers, BytesIO(body))
                             for body in (first, busy)]
                with patch("fixtures.urlopen", side_effect=responses) as request, patch("fixtures.time.sleep") as sleep:
                    code, _ = ServerFixture().request("/writer", RUNNER, {"nonce": "same"},
                                                      url="http://localhost", retry_store_busy=enabled)
                self.assertEqual((code, request.call_count), (503, calls))
                if calls == 2:
                    original, replay = (call.args[0] for call in request.call_args_list)
                    self.assertEqual((original.full_url, original.data), (replay.full_url, replay.data))
                    sleep.assert_called_once_with(1)
                else:
                    sleep.assert_not_called()


class WriterTest(WriterBase, unittest.TestCase):
    def test_verified_no_change_requires_explicit_permission_and_records_terminal_evidence(self):
        evidence = {"base_sha": HEAD, "candidates": "Kept the existing rollback guard; replacement loses coverage.",
                    "checks": "Rollback integration test passed."}
        for allowed in (False, True):
            with self.subTest(allowed=allowed):
                criteria = ["Verified no-change is acceptable."] if allowed else ["Ship a fix."]
                item_id, execution_id = self.pr_item("checked_in", goal="Audit rollback", acceptance_criteria=criteria)
                binding, token, _ = self.register(item_id, execution_id)
                route = f"/v1/items/{item_id}/executions/{execution_id}"
                body = {"attempt_id": binding["writer"]["attempt_id"], "expected_version": binding["version"],
                        "stage": "development", "outcome": "no_change", "no_change": evidence}
                self.ok(route + "/result", token, {**body, "no_change": {**evidence, "checks": ""}}, 422)
                closed = self.ok(route + "/result", token, body, 200 if allowed else 409)
                if not allowed:
                    self.assertEqual(self.ok("/v1/writer", token)["version"], binding["version"])
                    continue
                self.assertEqual(closed["state"]["status"], "completed")
                self.assertIsNone(closed["state"]["primary_pr"])
                self.assertTrue(closed["state"]["final_output"]["verified_no_change"])
                self.assertEqual((closed["writer"]["state"], closed["writer"]["building"]), ("ended", False))
                self.ok("/v1/writer", token, code=401)
                with connect(self.path) as db:
                    markdown = db.execute("SELECT markdown FROM reports WHERE execution_id=?",
                                          (execution_id,)).fetchone()[0]
                    details = db.execute("SELECT details_json FROM transition_history WHERE execution_id=? AND event='result'",
                                         (execution_id,)).fetchone()[0]
                self.assertTrue(all(value in markdown for value in evidence.values()))
                self.assertEqual(json.loads(details)["no_change"], evidence)
                closed_list = "/v1/operator/executions?kind=closed"
                rows = self.ok(closed_list + "&outcome=no_change", RUNNER)["items"]
                self.assertEqual([row["outcome"] for row in rows], ["no_change"])
                self.assertEqual(self.ok(closed_list + "&outcome=report_stored", RUNNER)["items"], [])
                counts = self.ok("/v1/operator/overview", RUNNER)["closed_24h"]
                self.assertEqual((counts["no_change"], counts["report_stored"]), (1, 0))

    def test_quarantine_writer_closes_without_pr_and_clears_only_the_linked_flag(self):
        flag = "flaky_test_suspected_" + "a" * 24
        other = "flaky_test_suspected_" + "b" * 24
        for kind in (flag, other):
            self.ok("/v1/flags", RUNNER, {"kind": kind, "reason": "repo: test name suspected flaky",
                                         "recovery": "Verify the run"}, method="PUT")
        item_id, execution_id = self.pr_item("checked_in", goal=f"Investigate {flag}")
        binding, token, _ = self.register(item_id, execution_id)
        route = f"/v1/items/{item_id}/executions/{execution_id}/result"
        markdown = "The named test passed; a different test failed.\nhttps://github.com/e/r/actions/runs/123"
        body = {"attempt_id": binding["writer"]["attempt_id"], "expected_version": binding["version"],
                "stage": "development", "outcome": "flaky_resolved", "flaky_flag": flag,
                "flaky_verdict": "not_flaky", "report_markdown": markdown}
        self.ok(route, token, {**body, "flaky_flag": other}, 409)
        self.ok(route, token, {**body, "report_markdown": "No evidence"}, 409)
        closed = self.ok(route, token, body)
        self.assertEqual(closed["state"]["status"], "completed")
        self.assertIsNone(closed["state"]["primary_pr"])
        self.assertIsNotNone(closed["writer"]["ended_at"])
        output = closed["state"]["final_output"]
        self.assertEqual(output["resolved_flaky_flag"], flag)
        with connect(self.path) as db:
            self.assertIn(markdown, db.execute("SELECT markdown FROM reports WHERE execution_id=?",
                                              (execution_id,)).fetchone()[0])
        flags = {row["kind"] for row in self.ok("/v1/flags", RUNNER)["flags"]}
        self.assertNotIn(flag, flags)
        self.assertIn(other, flags)
        row = self.ok("/v1/operator/executions?kind=closed", RUNNER)["items"][0]
        self.assertEqual((row["outcome"], row["resolved_flaky_flag"]), ("report_stored", flag))

    def test_report_stages_keep_building_and_reject_delivery_handoff(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        draft = "# Evidence report\n"
        for stage in STAGES:
            with self.subTest(stage=stage):
                self.assertEqual(binding["state"]["stage"], stage)
                self.assertTrue(binding["writer"]["building"])
                revision = binding["writer"]["capacity_revision"]
                self.ok("/v1/writer/capacity", token, {
                    "phase": "delivering", "expected_revision": revision,
                    "handoff_head": HEAD}, 409)
                current = self.ok("/v1/writer", token)
                self.assertTrue(current["writer"]["building"])
                self.assertEqual(current["writer"]["capacity_revision"], revision)
                self.assertEqual(current["writer"]["attempt_id"], binding["writer"]["attempt_id"])
                fields = ({"report_markdown": draft} if stage == "report_drafting"
                          else {"report_revision": digest(draft)})
                binding = self.submit(token, current, **fields)
        self.assertEqual(binding["state"]["status"], "completed")

    def test_result_receipt_fingerprints_complete_validated_body_and_writer(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        body = {"attempt_id": binding["writer"]["attempt_id"], "stage": "report_drafting",
                "expected_version": binding["version"], "outcome": "succeeded", "report_markdown": "Report"}
        route = f"/v1/items/{item_id}/executions/{execution_id}/result"
        headers = {"Idempotency-Key": "result"}
        status, response = self.request(route, token, body, headers)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.request(route, token, {**body, "review_notes": None}, headers),
                         (status, response))
        with connect(self.path) as db:
            stored = db.execute("SELECT request_digest FROM request_receipts WHERE idempotency_key='result'").fetchone()[0]
        canonical = dict.fromkeys((
            "retry_after_seconds", "wait", "question", "failure_reason", "candidate",
            "report_revision", "report_review_notes", "reviewed_candidate", "review_notes", "pr_url",
        ))
        self.assertEqual(stored, digest(encode({
            "body": {**canonical, **body}, "writer_id": binding["writer"]["id"]})))

    def test_long_queue_new_writer_has_fresh_active_and_stage_age_without_overdue_warning(self):
        queued_at = (datetime.now(UTC) - timedelta(days=3)).isoformat(timespec="microseconds")
        item_id, execution_id = self.item()
        with write_transaction(self.path) as db:
            db.execute("UPDATE work_items SET created_at=? WHERE id=?", (queued_at, item_id))
            db.execute("UPDATE executions SET created_at=?, updated_at=? WHERE id=?",
                       (queued_at, queued_at, execution_id))
            db.execute("UPDATE transition_history SET created_at=? WHERE execution_id=?",
                       (queued_at, execution_id))
            db.execute("UPDATE operator_progress SET last_advanced_at=? WHERE execution_id=?",
                       (queued_at, execution_id))
        board = f"/v1/operator/items/{item_id}"
        queued = self.ok(board, OWNER)["item"]
        self.assertIsNone(queued["active_started_at"])
        self.assertIsNone(queued["active_age_seconds"])
        self.assertIsNone(queued["stage_started_at"])
        binding, token, _ = self.register(item_id, execution_id)
        with connect(self.path) as db:
            started = db.execute("SELECT started_at FROM attempts WHERE id=?",
                                 (binding["writer"]["attempt_id"],)).fetchone()[0]
        for route in (board, f"/v1/operator/executions/{execution_id}/timeline",
                      "/v1/operator/executions"):
            result = self.ok(route, OWNER)
            active = result["item"] if "item" in result else result["items"][0]
            self.assertEqual(active["created_at"], queued_at)
            self.assertEqual(active["last_advanced_at"], queued_at)
            self.assertEqual(active["active_started_at"], started)
            self.assertEqual(active["stage_started_at"], started)
            self.assertLess(active["active_age_seconds"], 60)
        self.assertNotIn("active_overdue", [
            flag["kind"] for flag in self.ok("/v1/writer", token)["flags"]])
        review = self.submit(token, binding, report_markdown="# Report\n")
        rework = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/result", token, {
            "attempt_id": review["writer"]["attempt_id"], "stage": "report_review",
            "expected_version": review["version"], "outcome": "changes_required",
            "report_revision": digest("# Report\n"), "report_review_notes": "Clarify evidence"})
        self.assertEqual(rework["state"]["stage"], "report_drafting")
        current = self.ok(board, OWNER)["item"]
        self.assertEqual(current["active_started_at"], started)
        self.assertEqual(current["stage_started_at"], current["last_advanced_at"])
        self.assertGreater(current["stage_started_at"], started)

    def test_overdue_age_survives_progress_stages_replacement_but_not_completion_or_rerun(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        started = datetime.now(UTC) - timedelta(minutes=91)
        with write_transaction(self.path) as db:
            db.execute("UPDATE attempts SET started_at=? WHERE execution_id=?",
                       (started.isoformat(timespec="microseconds"), execution_id))
        route = f"/v1/items/{item_id}/executions/{execution_id}/writer"
        self.ok(route, RUNNER, {"captain_id": self.captain["id"], "writer_id": binding["writer"]["id"],
                               "session_id": "original", "state": "busy"}, method="PATCH")
        self.ok("/v1/writer/progress", token, {"note": "Still drafting; no blocker"})
        first = next(flag for flag in self.ok("/v1/writer", token)["flags"]
                     if flag["kind"] == "active_overdue")
        self.assertIn("Still drafting; no blocker", first["reason"])
        self.assertIn("session original", first["recovery"])
        binding = self.submit(token, binding, report_markdown="# Report\n")
        reviewed = next(flag for flag in self.ok("/v1/writer", token)["flags"]
                        if flag["kind"] == "active_overdue")
        self.assertEqual(reviewed["first_seen"], first["first_seen"])
        self.assertIn("stage report_review", reviewed["reason"])
        replacement, replacement_token, _ = self.register(
            item_id, execution_id, replaces=binding["writer"]["id"], replaced_stopped=True)
        replaced = next(flag for flag in self.ok("/v1/writer", replacement_token)["flags"]
                        if flag["kind"] == "active_overdue")
        self.assertEqual(replaced["first_seen"], first["first_seen"])
        self.assertIn(replacement["writer"]["id"], replaced["recovery"])
        board = f"/v1/operator/items/{item_id}"
        active = self.ok(board, OWNER)["item"]
        self.assertEqual(active["active_started_at"], started.isoformat(timespec="microseconds"))
        self.assertGreaterEqual(active["active_age_seconds"], 91 * 60)
        binding = self.submit(replacement_token, replacement, report_revision=digest("# Report\n"))
        done = self.submit(replacement_token, binding, report_revision=digest("# Report\n"))
        self.assertEqual(done["state"]["status"], "completed")
        closed = self.ok(board, OWNER)["item"]
        self.assertEqual(closed["active_started_at"], active["active_started_at"])
        self.assertEqual(closed["active_age_seconds"], max(0, int((
            datetime.fromisoformat(closed["closed_at"]) - started).total_seconds())))
        self.assertNotIn("active_overdue", [flag["kind"] for flag in self.ok("/v1/flags", RUNNER)["flags"]])
        rerun = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/rerun", OWNER,
                       {"expected_version": done["version"], "target": "report"})
        fresh, _, _ = self.register(item_id, rerun["id"])
        self.assertEqual(fresh["id"], rerun["id"])
        current = self.ok(board, OWNER)["item"]
        self.assertNotEqual(current["active_started_at"], active["active_started_at"])
        self.assertLess(current["active_age_seconds"], 60)
        self.assertNotIn("active_overdue", [flag["kind"] for flag in self.ok("/v1/flags", RUNNER)["flags"]])

    def test_overdue_delivery_surfaces_known_blocker_actor_and_trigger_through_existing_reads(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        self.assertEqual(delivery["state"]["status"], "waiting_for_external")
        started = datetime.now(UTC) - timedelta(minutes=91)
        with write_transaction(self.path) as db:
            db.execute("UPDATE attempts SET started_at=? WHERE execution_id=?",
                       (started.isoformat(timespec="microseconds"), delivery["id"]))
        self.ok("/v1/flags", RUNNER, {
            "kind": "review_wait", "item_id": delivery["item_id"], "execution_id": delivery["id"],
            "reason": "Required independent final-head review pending for reviewer R",
            "recovery": "Reviewer R approves exact head " + HEAD + "; same writer resumes delivery",
        }, method="PUT")
        self.ok(f"/v1/items/{delivery['item_id']}/captain-actions", RUNNER, {
            "captain_id": self.captain["id"], "action": "review requested",
            "reason": "Reviewer R owns exact-head approval; resume on review; CI is green",
        }, code=201)
        current = self.ok("/v1/writer", token)
        warning = next(flag for flag in current["flags"] if flag["kind"] == "active_overdue")
        self.assertIn("stage delivery, status waiting_for_external", warning["reason"])
        self.assertIn("Required independent final-head review pending for reviewer R", warning["reason"])
        self.assertIn("CI is green", warning["reason"])
        self.assertIn("Reviewer R approves exact head " + HEAD, warning["recovery"])
        self.assertIn(delivery["writer"]["id"], warning["recovery"])
        briefing = shift.status(lambda route: self.ok(route, RUNNER), {"repositories": ["repo"]})
        self.assertIn("active_overdue", [flag["kind"] for flag in briefing["flags"]])
        self.assertEqual(current["version"], delivery["version"])
        self.assertEqual(current["state"], delivery["state"])
        self.assertEqual(current["writer"]["capacity_revision"], delivery["writer"]["capacity_revision"])

    def test_writer_claims_a_named_item_and_carries_it_through_every_stage(self):
        head, _ = self.item()
        item_id, execution_id = self.item()
        binding, token, body = self.register(item_id, execution_id)
        self.assertEqual((binding["state"]["status"], binding["writer"]["state"]), ("running", "launching"))
        self.assertIsNotNone(binding["writer"]["attempt_id"])
        replay = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, body)
        self.assertEqual(replay["writer"]["id"], binding["writer"]["id"])
        self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER,
                dict(body, token_digest=digest("other")), 409)
        self.register(item_id, execution_id, code=409)
        self.assertEqual(self.ok(f"/v1/items/{head}", OWNER)["execution"]["state"]["status"], "queued")

        other, _ = self.item()
        self.ok(f"/v1/items/{other}", token, code=403)
        self.ok("/v1/flags", token, code=403)
        self.ok("/v1/writer", RUNNER, code=403)
        self.assertEqual(self.ok("/v1/writer", token)["writer"]["id"], binding["writer"]["id"])
        self.ok(f"/v1/items/{item_id}/executions/{execution_id}/result", RUNNER, {
            "attempt_id": binding["writer"]["attempt_id"], "stage": "report_drafting",
            "expected_version": binding["version"], "outcome": "succeeded", "report_markdown": "# R\n",
        }, 403)
        self.ok("/v1/writer/progress", token, {"note": "Drafting"})

        binding = self.submit(token, binding, report_markdown="# Report\n")
        self.assertEqual((binding["state"]["stage"], binding["state"]["status"]), ("report_review", "running"))
        for _ in ("report_review", "report_storage"):
            binding = self.submit(token, binding, report_revision=digest("# Report\n"))
        self.assertEqual(binding["state"]["status"], "completed")
        self.ok("/v1/writer", token, code=401)

    def test_report_finalization_ends_the_writer(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        native = "12345678-1234-1234-1234-123456789abc"
        route = f"/v1/items/{item_id}/executions/{execution_id}/writer"
        self.ok(route, RUNNER, {"captain_id": self.captain["id"], "writer_id": binding["writer"]["id"],
                               "session_id": native, "session_url": "codex://threads/" + native},
                method="PATCH")
        binding = self.submit(token, binding, report_markdown="# Report\n")
        binding = self.submit(token, binding, report_revision=digest("# Report\n"))
        self.assertEqual(binding["state"]["stage"], "report_storage")
        finished = self.submit(token, binding, report_revision=digest("# Report\n"))
        self.assertEqual(finished["state"]["status"], "completed")
        with connect(self.path, mode="ro") as db:
            writer = db.execute("SELECT * FROM writers WHERE id=?", (binding["writer"]["id"],)).fetchone()
        self.assertIsNotNone(writer["ended_at"])
        self.assertEqual((writer["end_reason"], writer["attempt_id"]), ("closed as completed", None))
        for url in (f"/v1/operator/items/{item_id}",
                    f"/v1/operator/executions/{execution_id}/timeline"):
            recorded = self.ok(url, OWNER)["item"]["writer"]
            self.assertEqual((recorded["state"], recorded["session_id"], recorded["session_url"],
                              recorded["session_availability"]),
                             ("ended", native, "codex://threads/" + native, "unverified"))
        history = self.ok("/v1/operator/executions?kind=closed", OWNER)["items"]
        self.assertEqual(history[0]["writer"]["session_id"], native)
        observer = self.ok("/v1/captains", RUNNER,
            {"session_ref": "observer", "charter_revision": "c1"}, 201)
        for availability in ("missing", "deleted"):
            self.ok(f"/v1/captains/{observer['id']}", RUNNER, {
                "charter_revision": "c1", "wake_count": 1, "state": "active",
                "sessions": [{"id": native, "name": "Ended writer [phx]", "availability": availability,
                              "runtime": self.RUNTIME}],
            }, method="PUT")
            recorded = self.ok(f"/v1/operator/items/{item_id}", OWNER)["item"]["writer"]
            self.assertEqual(recorded["session_availability"], availability)

    def test_queued_writer_history_is_not_an_active_writer_or_a_replacement_session(self):
        item_id, execution_id = self.item()
        binding, _, _ = self.register(item_id, execution_id)
        route = f"/v1/items/{item_id}/executions/{execution_id}/writer"
        writer_id = binding["writer"]["id"]
        self.ok(route, RUNNER, {"captain_id": self.captain["id"], "writer_id": writer_id,
                               "session_id": "recorded-session"}, method="PATCH")
        self.ok(route + "/withdraw", RUNNER, {"captain_id": self.captain["id"],
                "writer_id": writer_id, "stopped": True, "reason": "Resume later"})
        recorded = self.ok(f"/v1/operator/items/{item_id}", OWNER)["item"]
        self.assertEqual((recorded["status"], recorded["writer"]["state"]), ("queued", "ended"))
        self.assertEqual(recorded["writer"]["session_id"], "recorded-session")
        self.assertIsNone(recorded["wait_reason"])
        self.assertIsNone(shift._summary(recorded)["writer"])
        builds = [self.register(*self.item())[0] for _ in range(5)]
        recorded = self.ok(f"/v1/operator/items/{item_id}", OWNER)["item"]
        self.assertIn("Building capacity exhausted", recorded["wait_reason"])
        self.assertEqual(recorded["writer"]["session_id"], "recorded-session")
        self.withdraw_binding(builds[0])
        replacement, _, _ = self.register(item_id, execution_id)
        recorded = self.ok(f"/v1/operator/items/{item_id}", OWNER)["item"]["writer"]
        self.assertEqual(recorded["id"], replacement["writer"]["id"])
        self.assertIsNone(recorded["session_id"])

    def test_concurrent_registrations_without_charter_limits_do_not_overfill(self):
        self.ok("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        items = [self.item() for _ in range(8)]
        bodies = [{"expected_version": self.version(item_id), "captain_id": self.captain["id"],
                   "runtime": "any-runtime", "nonce": token_urlsafe(16),
                   "token_digest": digest(token_urlsafe(32))}
                  for item_id, _ in items]

        def register(index):
            item_id, execution_id = items[index]
            return self.request(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, bodies[index])

        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(register, range(8)))
        self.assertEqual(sorted(code for code, _ in responses), [200] + [409] * 7)
        winner = next(response for code, response in responses if code == 200)
        refused = next(response for code, response in responses if code == 409)
        self.assertIn("max_writers=1", refused["detail"])
        self.assertIn(winner["writer"]["id"], refused["detail"])
        winner_index = next(index for index, (code, _) in enumerate(responses) if code == 200)
        replay_code, replay = register(winner_index)
        self.assertEqual(replay_code, 200, replay)
        self.assertEqual(replay["writer"]["id"], winner["writer"]["id"])

    def test_initial_five_counts_sessions_not_unassigned_queued_items(self):
        queued = [self.item() for _ in range(10)]
        for index, (item_id, execution_id) in enumerate(queued[:5]):
            binding, _, _ = self.register(item_id, execution_id)
            self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER,
                    {"captain_id": self.captain["id"], "writer_id": binding["writer"]["id"],
                     "session_id": f"native-{index}",
                     "state": ("busy", "idle", "error", "stopped", "busy")[index]}, method="PATCH")
        status = self.ok("/v1/dispatch/settings", OWNER)
        self.assertEqual((status["max_writers"], status["active_writers"]), (10, 5))
        self.register(*queued[5], code=409)

    def test_failed_and_cancelled_writers_release_capacity(self):
        self.ok("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        for ending in ("failed", "cancelled"):
            with self.subTest(ending=ending):
                item_id, execution_id = self.item()
                binding, _, _ = self.register(item_id, execution_id)
                action = "close-failure" if ending == "failed" else "cancel"
                self.ok(f"/v1/items/{item_id}/executions/{execution_id}/{action}", OWNER,
                        {"expected_version": binding["version"], "reason": "Cannot continue"})
                self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer/withdraw", RUNNER,
                        {"captain_id": self.captain["id"], "writer_id": binding["writer"]["id"],
                         "reason": "stopped", "stopped": True})
                closed = self.wait_execution(item_id, ending)
                self.assertEqual(closed["state"]["status"], ending)
                following, following_execution = self.item()
                launched, _, _ = self.register(following, following_execution)
                self.ok(f"/v1/items/{following}/executions/{following_execution}/writer/withdraw", RUNNER,
                        {"captain_id": self.captain["id"], "writer_id": launched["writer"]["id"],
                         "reason": "never launched"})


    def test_raising_and_lowering_share_one_workspace_budget(self):
        self.ok("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        first_item, first_execution = self.item()
        first, token, _ = self.register(first_item, first_execution)
        self.ok("/v1/dispatch/settings", token, {"max_writers": 9}, 403, method="PUT")
        self.ok("/v1/dispatch/settings", token, code=403)
        self.ok("/v1/repositories", OWNER, {"id": "other", "remote": "https://github.com/e/other.git"})
        other = self.ok("/v1/items", OWNER, {"repository_id": "other", "goal": "Other repo",
                                           "target": "report"}, 201)
        # A different Captain or repository cannot bypass the saved budget.
        captain = self.ok("/v1/captains", RUNNER, {"session_ref": "second", "charter_revision": "old"}, 201)
        self.register(other["id"], other["execution"]["id"], captain=captain["id"], code=409)
        self.ok("/v1/dispatch/settings", OWNER, {"max_writers": 2, "max_building_writers": 2}, method="PUT")
        second, _, _ = self.register(other["id"], other["execution"]["id"], captain=captain["id"])
        saved = self.ok("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        self.assertEqual((saved["active_writers"], saved["max_writers"]), (2, 1))
        queued, execution = self.item()
        self.register(queued, execution, code=409)
        # Existing work keeps its writer token and next stage when lowered below usage.
        advanced = self.submit(token, first, report_markdown="# Continue\n")
        self.assertEqual(advanced["writer"]["id"], first["writer"]["id"])
        replacement, _, _ = self.register(
            first_item, first_execution, replaces=first["writer"]["id"], replaced_stopped=True)
        self.assertEqual(replacement["writer"]["replaced_id"], first["writer"]["id"])
        for binding in (replacement, second):
            self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/writer/withdraw",
                    RUNNER, {"captain_id": binding["writer"]["captain_id"],
                             "writer_id": binding["writer"]["id"], "reason": "never launched"})
            if binding is replacement:
                self.register(queued, execution, code=409)
        self.register(queued, execution)

    def test_queued_binding_survives_steering_and_resumes_its_writer(self):
        item_id, execution_id = self.item()
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET ready_since=? WHERE id=?", (2**42, execution_id))
        binding, token, _ = self.register(item_id, execution_id)
        self.assertEqual((binding["state"]["status"], binding["writer"]["attempt_id"]), ("queued", None))
        self.ok(f"/v1/items/{item_id}/executions/{execution_id}", OWNER,
                {"expected_version": self.version(item_id), "priority": "urgent"}, method="PATCH")
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET ready_since=0 WHERE id=?", (execution_id,))
        settings = "/v1/dispatch/settings"
        self.ok(settings, OWNER, {"paused": True}, method="PUT")
        waiting = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual((waiting["state"]["status"], waiting["writer"]["attempt_id"]), ("queued", None))
        self.assertTrue(waiting["writer"]["building"])
        self.assertEqual(waiting["writer"]["id"], binding["writer"]["id"])

        self.ok(settings, OWNER, {"paused": False}, method="PUT")
        attempt = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual(attempt["state"]["status"], "running")
        self.assertIsNotNone(attempt["writer"]["attempt_id"])

        self.ok(settings, OWNER, {"paused": True}, method="PUT")
        self.ok("/v1/writer/progress", token, {"note": "Drafting"})
        active = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual(active["writer"]["attempt_id"], attempt["writer"]["attempt_id"])
        following = self.submit(token, attempt, report_markdown="# Continue while paused\n")
        self.assertEqual((following["state"]["stage"], following["state"]["status"]), ("report_review", "queued"))
        self.assertIsNotNone(following["state"]["report_draft"])
        self.assertIsNone(following["writer"]["attempt_id"])

        self.ok(settings, OWNER, {"paused": False, "pause_scope": {
            "runtime": self.RUNTIME, "reason": "Only new writers in this scope should wait",
        }}, method="PUT")
        resumed = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual((resumed["state"]["stage"], resumed["state"]["status"]), ("report_review", "running"))
        self.assertEqual(resumed["writer"]["id"], binding["writer"]["id"])
        self.assertIsNotNone(resumed["writer"]["attempt_id"])
        self.assertNotEqual(resumed["writer"]["attempt_id"], attempt["writer"]["attempt_id"])

    def test_pause_replacement_ownership_and_withdrawal(self):
        item_id, execution_id = self.item()
        with write_transaction(self.path) as db:
            db.execute("UPDATE dispatch_settings SET paused=1")
        self.register(item_id, execution_id, code=409)
        with write_transaction(self.path) as db:
            db.execute("UPDATE dispatch_settings SET paused=0")
        first, old_token, _ = self.register(item_id, execution_id)
        writer = f"/v1/items/{item_id}/executions/{execution_id}/writer"
        rival = self.ok("/v1/captains", RUNNER, {"session_ref": "chat-2", "charter_revision": "c1"}, 201)
        self.ok(writer, RUNNER, {"captain_id": rival["id"], "writer_id": first["writer"]["id"],
                                 "session_id": "s-1"}, 409, method="PATCH")
        confirmed = self.ok(writer, RUNNER, {"captain_id": self.captain["id"], "writer_id": first["writer"]["id"],
                                             "session_id": "s-1", "session_url": "ghapp://sessions/s-1"},
                            method="PATCH")
        self.assertEqual((confirmed["writer"]["state"], confirmed["writer"]["session_id"]), ("busy", "s-1"))

        self.register(item_id, execution_id, replaces=first["writer"]["id"], code=409)
        second, token, _ = self.register(item_id, execution_id, captain=rival["id"],
                                          replaces=first["writer"]["id"], replaced_stopped=True)
        self.assertNotEqual(second["writer"]["attempt_id"], first["writer"]["attempt_id"])
        self.ok("/v1/writer", old_token, code=401)
        self.assertEqual(self.ok("/v1/writer", token)["writer"]["replaced_id"], first["writer"]["id"])

        self.ok(writer, RUNNER, {"captain_id": rival["id"], "writer_id": second["writer"]["id"],
                                 "session_id": "s-2"}, method="PATCH")
        withdrawal = {"captain_id": rival["id"], "writer_id": second["writer"]["id"], "reason": "Reassigned"}
        self.ok(writer + "/withdraw", RUNNER, withdrawal, 409)
        ended = self.ok(writer + "/withdraw", RUNNER, dict(withdrawal, stopped=True))
        self.assertEqual((ended["state"]["status"], ended["writer"]["state"]), ("queued", "ended"))

    def test_withdrawing_a_stopped_writer_confirms_a_pending_owner_stop(self):
        item_id, execution_id = self.item()
        first, _, _ = self.register(item_id, execution_id)
        writer = f"/v1/items/{item_id}/executions/{execution_id}/writer"
        self.ok(writer, RUNNER, {"captain_id": self.captain["id"], "writer_id": first["writer"]["id"],
                                 "session_id": "s-1"}, method="PATCH")
        self.ok(f"/v1/items/{item_id}/executions/{execution_id}/cancel", OWNER,
                {"expected_version": self.version(item_id), "reason": "Not needed"})
        self.register(item_id, execution_id, replaces=first["writer"]["id"], replaced_stopped=True, code=409)
        ended = self.ok(writer + "/withdraw", RUNNER, {"captain_id": self.captain["id"], "reason": "Worker crashed",
                                                     "writer_id": first["writer"]["id"], "stopped": True})
        self.assertEqual((ended["state"]["stopping"], ended["state"]["pending_output"], ended["writer"]["state"]),
                         (None, "cancelled", "ended"))


class WriterCommandTest(WriterBase, unittest.TestCase):
    def test_work_cli_confirms_cancel_and_retires_writer_without_withdrawal(self):
        item_id, execution_id = self.pr_item("checked_in")
        binding, token, _ = self.register(item_id, execution_id)
        route = f"/v1/items/{item_id}/executions/{execution_id}"
        with patch.object(work_cli, "credential", return_value=(self.url, token)), \
                patch.object(work_cli, "record_retired") as retired, patch.object(work_cli, "print_json") as printed:
            args = Namespace(work_command="stop-confirmed", no_outstanding_effects=True)
            with self.assertRaisesRegex(ValueError, "No stop request"):
                work_cli.run_work(args)
            stopping = self.ok(route + "/cancel", OWNER, {"expected_version": binding["version"], "reason": "Not needed"})
            self.assertIn("phx work stop-confirmed --no-outstanding-effects", stopping["state"]["wait"]["reason"])
            self.ok(route + "/stop-confirmed", token,
                    {"expected_version": stopping["version"], "stage": "development"}, 409)
            work_cli.run_work(args)
        closed = json.loads(encode(printed.call_args.args[0]))
        self.assertEqual(closed["state"]["status"], "cancelled")
        retired.assert_called_once()
        self.ok("/v1/writer", token, code=401)
        with connect(self.path) as db:
            building, ended = db.execute("SELECT building, ended_at FROM writers WHERE id=?",
                                         (binding["writer"]["id"],)).fetchone()
        self.assertEqual(building, 0)
        self.assertIsNotNone(ended)

    def test_writer_confirms_cancel_in_delivery_without_an_open_attempt(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        waiting = self.observe(delivery, state="closed")
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        self.assertEqual(waiting["state"]["status"], "waiting_for_input")
        self.assertIsNone(self.ok("/v1/writer", token)["writer"]["attempt_id"])
        stopping = self.ok(route + "/cancel", OWNER, {"expected_version": waiting["version"], "reason": "Not needed"})
        body = {"expected_version": stopping["version"], "stage": "delivery"}
        self.ok(route + "/stop-confirmed", token, {**body, "stage": "development"}, 409)
        stopped = self.ok(route + "/stop-confirmed", token, body)
        self.assertEqual(stopped["state"]["status"], "cancelled")
        self.ok("/v1/writer", token, code=401)

    def test_work_cli_pins_the_attempt_and_asks_a_question(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        worktree = self.path.parent / "worktree"
        worktree.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=worktree, check=True)
        git_path = subprocess.run(["git", "rev-parse", "--git-path", "phalanx-writer.json"], cwd=worktree,
                                  check=True, capture_output=True, text=True).stdout.strip()
        (worktree / git_path).write_text(json.dumps({"token": token, "base_url": self.url}), encoding="utf-8")
        (worktree / "result.json").write_text(json.dumps({"outcome": "succeeded", "report_markdown": "# R\n"}),
                                              encoding="utf-8")

        def work(*arguments, code=0):
            result = run_cli(["work", *arguments], cwd=worktree)
            self.assertEqual(result.returncode, code, result.stderr)
            return json.loads(result.stdout) if code == 0 else result.stderr

        self.assertEqual(work("progress", "--note", "Outlining")["writer"]["progress_note"], "Outlining")
        drafted = work("result", "--attempt", binding["writer"]["attempt_id"], "--file", "result.json")
        self.assertEqual(drafted["state"]["stage"], "report_review")
        resent = work("result", "--attempt", binding["writer"]["attempt_id"], "--file", "result.json", code=1)
        self.assertIn("is not open", resent)
        self.assertEqual(work("status")["version"], drafted["version"])
        asked = work("question", "Which audience?", "--attempt", drafted["writer"]["attempt_id"],
                     "--handoff", "Outline drafted", "--option", "Ops")
        self.assertEqual(asked["state"]["status"], "waiting_for_input")
        self.assertEqual(asked["state"]["wait"]["reason"], "Which audience?")
        self.assertIsNone(work("status")["last_reply"])
        self.assertIsNone(work("next")["last_reply"])
        route = f"/v1/items/{item_id}/executions/{execution_id}"
        for index, actor in enumerate(("owner", "captain")):
            with self.subTest(answered_by=actor):
                answer = f"Use the {actor}'s exact instructions.\n  Preserve this detail."
                body = {"expected_version": asked["version"], "answer": answer}
                if actor == "captain":
                    body["answered_by"] = actor
                headers = {"Idempotency-Key": f"reply-{index}"}
                queued = self.ok(route + "/reply", OWNER, body, headers=headers)
                self.assertEqual(self.ok(route + "/reply", OWNER, body, headers=headers), queued)
                self.ok(route + "/reply", token, body, 403,
                        headers={"Idempotency-Key": f"writer-reply-{index}"})
                self.ok(route + "/reply", OWNER, body, 409,
                        headers={"Idempotency-Key": f"stale-reply-{index}"})
                timeline = self.ok(route + "/timeline", OWNER)
                persisted = next(event for event in reversed(timeline) if event["event"] == "reply")
                expected = {"answer": answer, "answered_by": actor, "version": queued["version"],
                            "created_at": persisted["created_at"]}
                self.assertEqual(persisted["details"]["answer"], answer)
                self.assertEqual(self.ok(f"/v1/items/{item_id}", OWNER)["last_reply"], expected)
                status = work("status")
                self.assertEqual(status["state"]["status"], "queued")
                self.assertEqual(status["last_reply"], expected)
                resumed = work("next")
                self.assertEqual(resumed["last_reply"], expected)
                self.assertGreater(resumed["version"], expected["version"])
                self.assertEqual(resumed["state"]["stage"], asked["state"]["stage"])
                self.assertNotEqual(resumed["writer"]["attempt_id"], drafted["writer"]["attempt_id"])
                self.assertEqual(work("next"), resumed)
                self.assertEqual(work("status")["last_reply"], expected)
                stale = work("question", "Stale question", "--attempt", drafted["writer"]["attempt_id"],
                             "--handoff", "Old attempt", code=1)
                self.assertIn("is not open", stale)
                if actor == "owner":
                    asked = work("question", "Which detail?", "--attempt", resumed["writer"]["attempt_id"],
                                 "--handoff", "Audience chosen")

    def test_work_transport_failure_is_not_an_authorization_or_stop_response(self):
        for error in (ConnectionRefusedError("refused"), TimeoutError("timed out"),
                      ConnectionResetError("connection lost")):
            with self.subTest(error=type(error).__name__):
                api = APIClient(self.url, "writer-token")
                with patch.object(api.opener, "open", side_effect=error):
                    with self.assertRaisesRegex(ValueError, "acceptance is unknown.*not a stop"):
                        api.call("/v1/writer/progress", body={"note": "Done"})
        for status in (401, 403, 409, 503):
            with self.subTest(status=status):
                error = HTTPError(self.url, status, "Rejected", {}, None)
                api = APIClient(self.url, "writer-token")
                with patch.object(api.opener, "open", side_effect=error):
                    with self.assertRaisesRegex(ValueError, f"HTTP {status}:") as failure:
                        api.call("/v1/writer")
                    self.assertNotIn("not a stop", str(failure.exception))

    def test_lost_result_reply_reconciles_accepted_attempt_without_replaying_next_stage(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        attempt = binding["writer"]["attempt_id"]
        payload = {"outcome": "succeeded", "report_markdown": "# Reviewed later\n"}
        api = APIClient(self.url, token)
        original = api.opener.open

        def lose_reply(*args, **options):
            response = original(*args, **options)
            if args[0].full_url.endswith("/result"):
                response.close()
                raise TimeoutError("reply lost after acceptance")
            return response

        with patch.object(api.opener, "open", side_effect=lose_reply), \
                patch.object(work_cli, "RESULT_RESEND_DELAYS", (0, 0)):
            with self.assertRaisesRegex(ValueError, "acceptance is unknown"):
                work_cli.post_result(api.call, attempt, payload)
        current = self.ok("/v1/writer", token)
        self.assertEqual(current["state"]["stage"], "report_review")
        self.assertNotEqual(current["writer"]["attempt_id"], attempt)
        with self.assertRaisesRegex(ValueError, "is not open"):
            work_cli.post_result(api.call, attempt, payload)
        route = f"/v1/items/{item_id}/executions/{execution_id}/result"
        body = {"attempt_id": attempt, "stage": binding["state"]["stage"],
                "expected_version": binding["version"], **payload}
        headers = {"Idempotency-Key": f"{attempt}-result"}
        replay = self.ok(route, token, body, headers=headers)
        self.assertEqual((replay["state"], replay["version"], replay["writer"]),
                         (current["state"], current["version"], current["writer"]))
        self.ok(route, token, {**body, "report_markdown": "Different mutation"}, 409, headers=headers)
        self.assertEqual(self.ok("/v1/writer", token)["version"], current["version"])

    def test_result_resend_after_lost_reply_replays_the_original_key(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        attempt = binding["writer"]["attempt_id"]
        api = APIClient(self.url, token)
        original = api.opener.open
        sent = []

        def lose_first_reply(request, *args, **options):
            response = original(request, *args, **options)
            if request.full_url.endswith("/result"):
                sent.append((request.headers.get("Idempotency-key"), request.data))
                if len(sent) == 1:
                    response.close()
                    raise TimeoutError("reply lost after acceptance")
            return response

        with patch.object(api.opener, "open", side_effect=lose_first_reply), \
                patch.object(work_cli, "RESULT_RESEND_DELAYS", (0, 0)):
            accepted = work_cli.post_result(api.call, attempt, {"outcome": "succeeded", "report_markdown": "# R\n"})
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(sent[0][0], f"{attempt}-result")
        current = self.ok("/v1/writer", token)
        self.assertEqual(current["state"]["stage"], "report_review")
        self.assertEqual((accepted["version"], accepted["state"]), (current["version"], current["state"]))
        with connect(self.path) as db:
            results = db.execute("SELECT COUNT(*) FROM transition_history WHERE execution_id=? AND event='result'",
                                 (execution_id,)).fetchone()[0]
        self.assertEqual(results, 1)

    def test_rejected_result_is_reported_once_and_never_resent(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        client = APIClient(self.url, token)
        routes = []

        def api(route, **options):
            routes.append(route)
            return client.call(route, **options)

        result_route = f"/v1/items/{item_id}/executions/{execution_id}/result"
        with patch.object(work_cli, "RESULT_RESEND_DELAYS", (0, 0)):
            with self.assertRaisesRegex(ValueError, "HTTP 409.*Nothing was recorded. Do not resend it unchanged"):
                work_cli.post_result(api, binding["writer"]["attempt_id"],
                                     {"outcome": "changes_required", "report_review_notes": "Too soon"})
        self.assertEqual(routes, ["/v1/writer", result_route])
        current = self.ok("/v1/writer", token)
        self.assertEqual((current["version"], current["writer"]["attempt_id"]),
                         (binding["version"], binding["writer"]["attempt_id"]))

    def test_conflict_after_resend_keeps_earlier_acceptance_unknown(self):
        binding = {"id": "e", "item_id": "i", "version": 3, "writer": {"attempt_id": "a"},
                   "state": {"stage": "development", "status": "running"}}
        outcomes = iter([APIError("lost", None), APIError("HTTP 409", 409, "version changed")])
        keys = []

        def api(route, body=None, key=None):
            if route == "/v1/writer":
                return binding
            keys.append(key)
            raise next(outcomes)

        with patch.object(work_cli, "RESULT_RESEND_DELAYS", (0, 0)):
            with self.assertRaisesRegex(ValueError, "earlier send's acceptance is unknown. Do not resend"):
                work_cli.post_result(api, "a", {"outcome": "succeeded", "candidate": HEAD})
        self.assertEqual(keys, ["a-result", "a-result"])

    def test_retired_writer_stops_cleanly_without_calling_the_api_again(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        drafted = self.submit(token, binding, report_markdown="# Report\n")
        reviewed = self.submit(token, drafted, report_revision=drafted["state"]["report_draft"])
        marker = self.path.parent / "git-dir"
        marker.mkdir()
        result = self.path.parent / "storage.json"
        result.write_text(json.dumps({"outcome": "succeeded",
                                      "report_revision": reviewed["state"]["report_draft"]}), encoding="utf-8")
        status, progress = Namespace(work_command="status"), Namespace(work_command="progress", note="Done")

        def work(arguments, current=token):
            (marker / work_cli.CREDENTIAL).write_text(json.dumps({"token": current, "base_url": self.url}),
                                                      encoding="utf-8")
            with patch.object(work_cli, "git_path", side_effect=lambda cwd, name: marker / name), \
                    patch("builtins.print") as output:
                work_cli.run_work(arguments)
            return json.loads(output.call_args.args[0])

        done = work(Namespace(work_command="result", attempt=reviewed["writer"]["attempt_id"], file=result, key=None))
        self.assertEqual(done["state"]["status"], "completed")
        with patch.object(work_cli.APIClient, "call") as call:
            for arguments in (status, progress):
                with self.subTest(command=arguments.work_command), \
                        self.assertRaisesRegex(work_cli.WriterRetired, "execution completed.*Stop: make no further"):
                    work(arguments)
            call.assert_not_called()
        (marker / work_cli.RETIRED).unlink()
        with self.assertRaisesRegex(work_cli.WriterRetired, r"HTTP 401 for /v1/writer\b.*Stop"):
            work(status)
        with patch.object(work_cli.APIClient, "call") as call:
            with self.assertRaisesRegex(work_cli.WriterRetired, r"HTTP 401 for /v1/writer \(recorded"):
                work(progress)
            call.assert_not_called()
        rerun = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/rerun", OWNER,
                        {"expected_version": done["version"], "target": "report"})
        _, replacement, _ = self.register(item_id, rerun["id"])
        self.assertEqual(work(status, replacement)["id"], rerun["id"])

    def test_writer_replies_are_isolated_by_item_and_execution(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        waiting = self.submit(token, binding, outcome="needs_input",
                              question={"prompt": "Which scope?", "handoff": "Draft pending"})
        route = f"/v1/items/{item_id}/executions/{execution_id}"
        self.ok(route + "/reply", OWNER, {"expected_version": waiting["version"], "answer": "Original only"},
                headers={"Idempotency-Key": "original-reply"})
        original_reply = self.ok("/v1/writer", token)["last_reply"]
        other_id, other_execution = self.item()
        other, other_token, _ = self.register(other_id, other_execution)
        self.assertIsNone(other["last_reply"])
        self.assertIsNone(self.ok("/v1/writer", other_token)["last_reply"])
        self.assertIsNone(self.ok("/v1/writer/attempt", other_token, method="POST")["last_reply"])
        self.ok(route + "/timeline", other_token, code=403)
        self.ok(f"/v1/items/{other_id}/executions/{other_execution}/timeline", token, code=403)
        resumed = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual(resumed["last_reply"], original_reply)
        drafted = self.submit(token, resumed, report_markdown="# Report\n")
        reviewed = self.submit(token, drafted, report_revision=drafted["state"]["report_draft"])
        done = self.submit(token, reviewed, report_revision=reviewed["state"]["report_draft"])
        rerun = self.ok(route + "/rerun", OWNER, {"expected_version": done["version"], "target": "report"})
        replacement, replacement_token, _ = self.register(item_id, rerun["id"])
        self.assertIsNone(replacement["last_reply"])
        self.assertIsNone(self.ok(f"/v1/items/{item_id}", OWNER)["last_reply"])
        self.assertIsNone(self.ok("/v1/writer", replacement_token)["last_reply"])
        self.assertIsNone(self.ok("/v1/writer/attempt", replacement_token, method="POST")["last_reply"])
        self.ok(route + "/timeline", replacement_token, code=403)
        self.ok("/v1/writer", token, code=401)

    def test_writer_status_recovers_current_context_with_existing_cli_shape(self):
        context = ['https://example.test/playlist?id=1', 'Approved "schema"\n  Privacy details\n$nonce']
        item = self.ok("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Write it", "target": "report",
            "context_links": context}, 201)
        item_id, execution_id = item["id"], item["execution"]["id"]
        binding, token, _ = self.register(item_id, execution_id)
        self.assertEqual(binding["context_links"], context)
        with patch.object(work_cli, "credential", return_value=(self.url, token)):
            for command in ("status", "next"):
                result = run_cli(["work", command])
                self.assertEqual(result.returncode, 0, result.stderr)
                current = json.loads(result.stdout)
                self.assertEqual(current["context_links"], context)
                for field in ("id", "item_id", "state", "version", "writer", "last_reply", "usage"):
                    self.assertEqual(current[field], binding[field])
                self.assertNotIn("request", current)
                self.assertNotIn("token_digest", current["writer"])

        waiting = self.submit(token, binding, outcome="needs_input",
                              question={"prompt": "Which detail?", "handoff": "Keep working"})
        route = f"/v1/items/{item_id}/executions/{execution_id}"
        queued = self.ok(route + "/reply", OWNER, {
            "expected_version": waiting["version"], "answer": "Update the accepted context"},
            headers={"Idempotency-Key": "context-reply"})
        updated = ['Current "schema"\nDo not retain the original context']
        steered = self.ok(route, OWNER, {
            "expected_version": queued["version"], "context_links": updated}, method="PATCH")
        current = self.ok("/v1/writer", token)
        self.assertEqual(current["context_links"], updated)
        self.assertEqual(current["version"], steered["execution"]["version"])
        self.assertEqual(self.ok("/v1/writer/attempt", token, method="POST")["context_links"], updated)

    def test_writer_context_defaults_empty_and_preserves_item_execution_fences(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                item_id, execution_id = self.item()
                if missing:
                    with write_transaction(self.path) as db:
                        db.execute("UPDATE work_items SET request_json=json_remove(request_json, '$.context_links') "
                                   "WHERE id=?", (item_id,))
                binding, token, _ = self.register(item_id, execution_id)
                self.assertEqual(binding["context_links"], [])
                self.assertEqual(self.ok("/v1/writer", token)["context_links"], [])
                drafted = self.submit(token, binding, report_markdown="# Report\n")
                reviewed = self.submit(token, drafted, report_revision=drafted["state"]["report_draft"])
                self.submit(token, reviewed, report_revision=reviewed["state"]["report_draft"])
                self.ok("/v1/writer", token, code=401)

        context = ["Only the first item's context"]
        item = self.ok("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Write it", "target": "report",
            "context_links": context}, 201)
        item_id, execution_id = item["id"], item["execution"]["id"]
        original, token, _ = self.register(item_id, execution_id)
        other_id, other_execution = self.item()
        other, other_token, _ = self.register(other_id, other_execution)
        self.assertEqual(self.ok("/v1/writer", other_token)["context_links"], [])
        self.assertEqual(self.ok("/v1/writer", token)["context_links"], context)
        self.ok(f"/v1/items/{item_id}", other_token, code=403)
        route = f"/v1/items/{item_id}/executions/{execution_id}"
        self.ok(route + "/timeline", other_token, code=403)
        self.ok(f"/v1/items/{other_id}/executions/{other_execution}/timeline", token, code=403)
        drafted = self.submit(token, original, report_markdown="# Report\n")
        reviewed = self.submit(token, drafted, report_revision=drafted["state"]["report_draft"])
        done = self.submit(token, reviewed, report_revision=reviewed["state"]["report_draft"])
        rerun = self.ok(route + "/rerun", OWNER, {"expected_version": done["version"], "target": "report"})
        replacement, replacement_token, _ = self.register(item_id, rerun["id"])
        self.assertEqual(replacement["context_links"], context)
        self.assertEqual(self.ok("/v1/writer", replacement_token)["context_links"], context)
        self.ok(route + "/timeline", replacement_token, code=403)
        self.ok("/v1/writer", token, code=401)
        self.ok("/v1/writer/attempt", token, code=401, method="POST")


class WriterCapacityTest(WriterBase, unittest.TestCase):
    def test_global_pause_defers_publication_without_retaining_building(self):
        binding, token, _ = self.register(*self.pr_item("ready_for_check_in"))
        review = self.submit(token, binding, candidate=HEAD)
        settings = "/v1/dispatch/settings"
        self.ok(settings, OWNER, {"paused": True}, method="PUT")

        reviewed = self.submit(token, review, reviewed_candidate=HEAD)
        self.assertEqual(reviewed["state"]["candidate"], HEAD)
        for waiting in (reviewed, self.ok("/v1/writer/attempt", token, method="POST")):
            self.assertEqual((waiting["state"]["stage"], waiting["state"]["status"]), ("publication", "queued"))
            self.assertIsNone(waiting["writer"]["attempt_id"])
            self.assertFalse(waiting["writer"]["building"])
            self.assertEqual(waiting["writer"]["id"], binding["writer"]["id"])
        self.assertEqual(self.ok(settings, OWNER)["active_writers"], 1)

        self.ok(settings, OWNER, {"paused": False}, method="PUT")
        publication = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual((publication["state"]["stage"], publication["state"]["status"]), ("publication", "running"))
        self.assertIsNotNone(publication["writer"]["attempt_id"])
        self.assertFalse(publication["writer"]["building"])

    def test_five_building_ten_total_and_publication_handoff(self):
        delivering = []
        for _ in range(5):
            binding, token = self.publish("ready_for_check_in")
            self.assertFalse(binding["writer"]["building"])
            delivering.append((binding, token))
        builds = [self.register(*self.item())[0] for _ in range(5)]
        status = self.ok("/v1/dispatch/settings", OWNER)
        self.assertEqual((status["building_writers"], status["delivering_writers"],
                          status["active_writers"]), (5, 5, 10))
        refused, _, _ = self.register(*self.item(), code=409)
        self.assertIn("Total capacity exhausted", refused["detail"])
        self.withdraw_binding(delivering[0][0])
        refused, _, _ = self.register(*self.item(), code=409)
        self.assertIn("Building capacity exhausted", refused["detail"])
        self.withdraw_binding(builds[0])
        self.register(*self.item())

    def test_simultaneous_new_builds_obey_five_with_spare_total(self):
        items = [self.item() for _ in range(8)]
        bodies = [{"expected_version": self.version(item_id), "captain_id": self.captain["id"],
                   "runtime": "native", "nonce": token_urlsafe(16),
                   "token_digest": digest(token_urlsafe(32))} for item_id, _ in items]
        def launch(index):
            item_id, execution_id = items[index]
            return self.request(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER,
                                bodies[index], retry_store_busy=True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(launch, range(8)))
        self.assertEqual(sorted(code for code, _ in results), [200] * 5 + [409] * 3,
                         [row for code, row in results if code not in (200, 409)])
        self.assertTrue(all("Building capacity exhausted" in row["detail"]
                            for code, row in results if code == 409))
        status = self.ok("/v1/dispatch/settings", OWNER)
        self.assertEqual((status["building_writers"], status["active_writers"]), (5, 5))

    def test_delivery_rework_waits_retains_total_and_has_priority_over_new_builds(self):
        publication, token = self.publish("ready_for_check_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        builds = [self.register(*self.item())[0] for _ in range(5)]
        waiting = self.capacity(token, "building")
        self.assertFalse(waiting["writer"]["building"])
        self.assertIn("Building capacity exhausted", waiting["writer"]["capacity_wait"])
        self.assertEqual(waiting["state"]["stage"], "delivery")
        initialize(self.path)
        self.withdraw_binding(builds[0])
        refused, _, _ = self.register(*self.item(), code=409)
        self.assertIn("waiting PR rework", refused["detail"])
        acquired = self.capacity(token, "building")
        self.assertTrue(acquired["writer"]["building"])
        self.assertEqual(acquired["writer"]["id"], delivery["writer"]["id"])
        revision = acquired["writer"]["capacity_revision"]
        replay = self.capacity(token, "building")
        self.assertEqual(replay["writer"]["capacity_revision"], revision)
        released = self.capacity(token, "delivering")
        self.assertFalse(released["writer"]["building"])
        # A stale release cannot give away a subsequently reacquired allocation.
        self.capacity(token, "building")
        self.ok("/v1/writer/capacity", token,
                {"phase": "delivering", "expected_revision": released["writer"]["capacity_revision"]}, 409)
        self.assertTrue(self.ok("/v1/writer", token)["writer"]["building"])
        self.capacity(token, "delivering")
        self.register(*self.item())

    def test_rework_reacquisition_is_atomic_with_competing_admissions(self):
        publication, token = self.publish("ready_for_check_in")
        self.submit(token, publication, pr_url=PR_URL)
        builds = [self.register(*self.item())[0] for _ in range(5)]
        self.capacity(token, "building")
        self.withdraw_binding(builds[0])
        item_id, execution_id = self.item()
        body = {"expected_version": self.version(item_id), "captain_id": self.captain["id"],
                "runtime": "native", "nonce": token_urlsafe(16), "token_digest": digest("new")}
        current = self.ok("/v1/writer", token)
        acquire = {"phase": "building", "expected_revision": current["writer"]["capacity_revision"]}
        with ThreadPoolExecutor(max_workers=2) as pool:
            rework = pool.submit(self.request, "/v1/writer/capacity", token, acquire)
            new = pool.submit(self.request, f"/v1/items/{item_id}/executions/{execution_id}/writer",
                              RUNNER, body)
        self.assertEqual(rework.result()[0], 200)
        self.assertTrue(rework.result()[1]["writer"]["building"])
        self.assertEqual(new.result()[0], 409)
        self.assertEqual(self.ok("/v1/dispatch/settings", OWNER)["building_writers"], 5)

    def test_rework_priority_is_fifo_and_ineligible_requests_do_not_starve_intake(self):
        first, first_token = self.publish("ready_for_check_in")
        first = self.submit(first_token, first, pr_url=PR_URL)
        second, second_token = self.publish("ready_for_check_in")
        self.submit(second_token, second, pr_url=PR_URL)
        builds = [self.register(*self.item())[0] for _ in range(5)]
        self.capacity(first_token, "building")
        self.capacity(second_token, "building")
        self.withdraw_binding(builds[0])
        self.assertFalse(self.capacity(second_token, "building")["writer"]["building"])
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET retry_at=? WHERE id=?", (2**42, first["id"]))
        current = self.ok("/v1/writer", first_token)
        self.ok("/v1/writer/capacity", first_token, {
            "phase": "building", "expected_revision": current["writer"]["capacity_revision"]}, 409)
        self.assertTrue(self.capacity(second_token, "building")["writer"]["building"])
        self.capacity(second_token, "delivering")
        self.register(*self.item())

    def test_unclaimed_rework_reserves_only_its_slots_and_expires(self):
        first, first_token = self.publish("ready_for_check_in")
        first = self.submit(first_token, first, pr_url=PR_URL)
        second, second_token = self.publish("ready_for_check_in")
        second = self.submit(second_token, second, pr_url=PR_URL)
        builds = [self.register(*self.item())[0] for _ in range(5)]
        self.capacity(first_token, "building")
        self.capacity(second_token, "building")
        for build in builds[:3]:
            self.withdraw_binding(build)
        queued = [self.item(), self.item()]

        def captain_status():
            return shift.status(lambda route: self.ok(route, RUNNER), {"repositories": ["repo"]})

        status = captain_status()
        reservations = status["building_reservations"]
        self.assertEqual([(row["writer_id"], row["slots"]) for row in reservations],
                         [(first["writer"]["id"], 1), (second["writer"]["id"], 1)])
        self.assertGreaterEqual(reservations[0]["age_seconds"], 0)
        self.assertEqual(status["launch_deficit"], 1)
        self.register(*queued[0])
        refused, _, _ = self.register(*queued[1], code=409)
        self.assertIn("waiting PR rework", refused["detail"])
        self.assertTrue(self.capacity(second_token, "building")["writer"]["building"])

        expired = (datetime.now(UTC) - timedelta(minutes=3)).isoformat(timespec="microseconds")
        with write_transaction(self.path) as db:
            db.execute("UPDATE writers SET building_requested_at=? WHERE id=?", (expired, first["writer"]["id"]))
        status = captain_status()
        self.assertEqual(status["building_reservations"], [])
        self.assertEqual(status["launch_deficit"], 1)
        self.assertIn("expired", self.ok("/v1/writer", first_token)["writer"]["capacity_wait"])
        self.register(*queued[1])
        retried = self.capacity(first_token, "building")["writer"]
        self.assertFalse(retried["building"])
        self.assertIn("expired", retried["capacity_notice"])
        self.assertNotEqual(retried["building_requested_at"], expired)

    def test_delivery_observation_does_not_end_a_writer_with_unpublished_rework(self):
        publication, token = self.publish("ready_for_check_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        self.assertTrue(self.capacity(token, "building")["writer"]["building"])
        observed = self.observe(delivery)
        self.assertEqual(observed["state"]["status"], "waiting_for_external")
        self.assertTrue(self.ok("/v1/writer", token)["writer"]["building"])
        current = self.ok("/v1/writer", token)
        self.ok("/v1/writer/capacity", token, {
            "phase": "delivering", "expected_revision": current["writer"]["capacity_revision"]}, 409)
        self.capacity(token, "delivering", head=OTHER)
        initialize(self.path)
        self.assertEqual(self.observe(delivery)["state"]["status"], "waiting_for_external")
        drift = next(flag for flag in self.ok("/v1/writer", token)["flags"] if flag["kind"] == "head_drift")
        self.assertIn(f"publication handoff {OTHER}", drift["reason"])
        board = self.ok("/v1/operator/executions?kind=open", OWNER)["items"]
        self.assertIn("publication handoff", board[0]["wait_reason"])
        self.assertEqual(self.observe(delivery, head_sha=OTHER)["state"]["status"], "completed")
        self.ok("/v1/writer", token, code=401)

    def test_merge_is_authoritative_during_building_or_mismatched_publication_handoff(self):
        for phase in ("building", "delivering"):
            with self.subTest(phase=phase):
                publication, token = self.publish("checked_in")
                delivery = self.submit(token, publication, pr_url=PR_URL)
                self.capacity(token, "building")
                if phase == "delivering":
                    self.capacity(token, "delivering", head=OTHER)
                merged = self.observe(delivery, state="closed", merged=True, merge_commit=MERGE)
                self.assertEqual(merged["state"]["status"], "completed")
                self.ok("/v1/writer", token, code=401)
                with connect(self.path) as db:
                    self.assertIsNone(db.execute("SELECT handoff_head FROM executions WHERE id=?",
                                                 (delivery["id"],)).fetchone()[0])

    def test_ready_dependency_waits_for_current_handoff_and_pins_its_revision(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        upstream = delivery["item_id"]
        dependencies = [{"upstream_id": upstream, "milestone": "ready_for_check_in"}]
        downstream, execution = self.pr_item("report", dependencies=dependencies)

        def downstream_execution():
            return self.ok(f"/v1/items/{downstream}", OWNER)["execution"]

        initial = self.observe(delivery)
        self.assertEqual(initial["state"]["ready_revision"]["head"], HEAD)
        self.assertEqual(downstream_execution()["unmet_dependencies"], [])
        rebuilding = self.capacity(token, "building")
        self.assertIsNone(rebuilding["state"]["ready_revision"])
        self.assertEqual(len(downstream_execution()["unmet_dependencies"]), 1)
        self.assertIsNone(self.observe(delivery)["state"]["ready_revision"])
        self.capacity(token, "delivering", head=OTHER)
        self.assertIsNone(self.observe(delivery)["state"]["ready_revision"])
        self.assertEqual(len(downstream_execution()["unmet_dependencies"]), 1)

        # Simulate evidence and cached admission left behind by a pre-fix server.
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET state_json=? WHERE id=?",
                       (encode(initial["state"]), delivery["id"]))
            db.execute("UPDATE executions SET dependency_wait_json=NULL WHERE id=?", (execution,))
        blocked, downstream_token, _ = self.register(downstream, execution)
        self.assertIsNone(blocked["writer"]["attempt_id"])

        current = self.observe(delivery, head_sha=OTHER)
        revision = current["state"]["ready_revision"]
        self.assertEqual(revision["head"], OTHER)
        self.assertEqual(downstream_execution()["unmet_dependencies"], [])
        claimed = self.ok("/v1/writer/attempt", downstream_token, method="POST")
        history = self.ok(f"/v1/items/{downstream}/executions/{execution}/timeline", OWNER)
        claim = next(event for event in history if event["event"] == "claim")
        self.assertEqual(claim["attempt_id"], claimed["writer"]["attempt_id"])
        self.assertEqual(claim["details"]["dependencies"], [{
            **dependencies[0], "execution_id": delivery["id"], "reference": PR_URL,
            "revision": OTHER, "reviewed_revision": revision,
        }])

    def test_legacy_ready_revision_refreshes_pickup_on_same_head_handoff(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        ready = self.observe(delivery)
        downstream, execution = self.pr_item("report", dependencies=[
            {"upstream_id": delivery["item_id"], "milestone": "ready_for_check_in"},
        ])

        def pickup():
            return self.ok(f"/v1/operator/items/{downstream}", OWNER)["item"]["pickup"]["eligible"]

        self.assertTrue(pickup())
        self.capacity(token, "building")
        self.stop_server(type(self).server)
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET state_json=? WHERE id=?",
                       (encode(ready["state"]), delivery["id"]))
            db.execute("UPDATE executions SET dependency_wait_json=NULL WHERE id=?", (execution,))
        self.start_server(self.path, PHALANX_LOCAL_BOARD="0")
        self.assertFalse(pickup())

        self.capacity(token, "delivering")
        self.assertTrue(pickup())
        self.assertEqual(self.observe(delivery)["state"]["ready_revision"], ready["state"]["ready_revision"])
        claimed, _, _ = self.register(downstream, execution)
        self.assertIsNotNone(claimed["writer"]["attempt_id"])

    def test_merge_before_deferred_publication_result_reconciles_without_a_new_writer(self):
        publication, token = self.publish("checked_in")
        writer_id = publication["writer"]["id"]
        # GitHub has merged, but publication bookkeeping has not reached Phalanx yet.
        early = self.observe(publication, state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual(early["version"], publication["version"])
        self.assertIsNone(early["state"]["final_output"])
        delivery = self.submit(token, publication, pr_url=PR_URL)
        self.assertEqual(delivery["writer"]["id"], writer_id)
        merged = self.observe(delivery, state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual(merged["state"]["status"], "completed")
        self.assertEqual(merged["state"]["final_output"]["merge_commit"], MERGE)
        self.ok("/v1/writer", token, code=401)
        self.ok("/v1/writer/progress", token, {"note": "Late outage update"}, 401)
        with connect(self.path, mode="ro") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM writers WHERE execution_id=?",
                                        (publication["id"],)).fetchone()[0], 1)

    def test_withdrawal_clears_superseded_handoff_and_recovers_delivery(self):
        publication, token = self.publish("ready_for_check_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        self.capacity(token, "building")
        self.capacity(token, "delivering", head=OTHER)
        self.assertEqual(self.observe(delivery)["state"]["status"], "waiting_for_external")
        self.withdraw_binding(delivery)
        self.assertEqual(self.observe(delivery)["state"]["status"], "completed")
        with connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT handoff_head FROM executions WHERE id=?",
                                         (delivery["id"],)).fetchone()[0])

    def test_withdrawal_does_not_restore_fenced_legacy_readiness(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        ready = self.observe(delivery)
        self.capacity(token, "building")
        self.capacity(token, "delivering", head=OTHER)
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET state_json=? WHERE id=?",
                       (encode(ready["state"]), delivery["id"]))

        self.withdraw_binding(delivery)
        current = self.ok(f"/v1/items/{delivery['item_id']}", OWNER)["execution"]
        self.assertIsNone(current["state"]["ready_revision"])
        self.assertEqual(self.observe(delivery, head_sha=OTHER)["state"]["ready_revision"]["head"], OTHER)

    def test_fenced_legacy_readiness_does_not_block_stop_confirmation(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        ready = self.observe(delivery)
        self.capacity(token, "building")
        self.capacity(token, "delivering", head=OTHER)
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET state_json=? WHERE id=?",
                       (encode(ready["state"]), delivery["id"]))

        item_id = delivery["item_id"]
        self.ok(f"/v1/items/{item_id}/executions/{delivery['id']}/cancel", OWNER,
                {"expected_version": self.version(item_id), "reason": "Not needed"})
        ended = self.withdraw_binding(delivery)
        self.assertEqual(ended["writer"]["state"], "ended")
        self.assertIsNone(ended["state"]["stopping"])
        self.assertEqual(ended["state"]["pending_output"], "cancelled")

    def test_capacity_cli_fences_the_reviewed_head_at_publication_handoff(self):
        publication, token = self.publish("ready_for_check_in")
        self.submit(token, publication, pr_url=PR_URL)
        with patch.object(work_cli, "credential", return_value=(self.url, token)), patch("builtins.print"):
            work_cli.run_work(Namespace(work_command="capacity", phase="building"))
            with patch.object(work_cli, "git_text", return_value=OTHER + "\n") as git:
                work_cli.run_work(Namespace(work_command="capacity", phase="delivering"))
            git.assert_called_once_with(None, "rev-parse", "HEAD", error=ValueError)
        current = self.ok("/v1/writer", token)
        self.assertFalse(current["writer"]["building"])
        self.assertEqual(current["writer"]["handoff_head"], OTHER)

    def test_lowering_building_preserves_allocations_and_raising_wakes_rework(self):
        publication, token = self.publish("ready_for_check_in")
        self.submit(token, publication, pr_url=PR_URL)
        builds = [self.register(*self.item())[0] for _ in range(5)]
        self.ok("/v1/dispatch/settings", OWNER, {"max_building_writers": 3}, method="PUT")
        self.assertFalse(self.capacity(token, "building")["writer"]["building"])
        for build in builds[:2]:
            self.withdraw_binding(build)
        self.assertFalse(self.capacity(token, "building")["writer"]["building"])
        self.ok("/v1/dispatch/settings", OWNER, {"max_building_writers": 4}, method="PUT")
        self.assertTrue(self.capacity(token, "building")["writer"]["building"])
        self.ok("/v1/dispatch/settings", OWNER, {"max_writers": 4}, method="PUT")
        self.capacity(token, "delivering")
        refused, _, _ = self.register(*self.item(), code=409)
        self.assertIn("Total capacity exhausted", refused["detail"])
        self.ok("/v1/dispatch/settings", OWNER, {"max_writers": 5}, method="PUT")
        self.register(*self.item())

    def test_replacement_transfers_waiting_rework_and_revokes_old_writer(self):
        publication, token = self.publish("ready_for_check_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        builds = [self.register(*self.item())[0] for _ in range(5)]
        waiting = self.capacity(token, "building")
        replacement, replacement_token, _ = self.register(
            delivery["item_id"], delivery["id"], replaces=delivery["writer"]["id"], replaced_stopped=True)
        self.assertFalse(replacement["writer"]["building"])
        self.assertEqual(replacement["writer"]["building_requested_at"], waiting["writer"]["building_requested_at"])
        self.ok("/v1/writer/capacity", token, {"phase": "building", "expected_revision": 0}, 401)
        self.withdraw_binding(builds[0])
        self.assertTrue(self.capacity(replacement_token, "building")["writer"]["building"])
        self.withdraw_binding(replacement)
        self.assertEqual(self.ok("/v1/dispatch/settings", OWNER)["building_writers"], 4)

    def test_recovered_self_review_cannot_claim_without_building(self):
        publication, token = self.publish("ready_for_check_in", publication_mode="draft")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        builds = [self.register(*self.item())[0] for _ in range(5)]
        self.observe(delivery, head_sha=OTHER, draft=True)
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET ready_since=? WHERE id=?", (2**42, delivery["id"]))
        current = self.ok("/v1/writer", token)
        self.ok("/v1/writer/capacity", token, {
            "phase": "building", "expected_revision": current["writer"]["capacity_revision"]}, 409)
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET ready_since=0 WHERE id=?", (delivery["id"],))
        waiting = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual(waiting["state"]["stage"], "self_review")
        self.assertIsNone(waiting["writer"]["attempt_id"])
        self.assertFalse(waiting["writer"]["building"])
        self.assertIn("Building capacity exhausted", waiting["writer"]["capacity_wait"])
        self.withdraw_binding(builds[0])
        reviewed = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertTrue(reviewed["writer"]["building"])
        self.assertIsNotNone(reviewed["writer"]["attempt_id"])
        published = self.submit(token, reviewed, reviewed_candidate=OTHER)
        self.assertFalse(published["writer"]["building"])


class WriterCaptainTest(WriterBase, unittest.TestCase):
    def test_compaction_counter_validation_and_omitted_telemetry(self):
        route = f"/v1/captains/{self.captain['id']}"
        body = {"charter_revision": "new-charter", "wake_count": 8, "state": "active"}
        self.assertIsNone(self.captain["compaction_count"])
        for invalid in (-1, True, 1.5, "2", 9007199254740992):
            with self.subTest(invalid=invalid):
                self.ok(route, RUNNER, dict(body, compaction_count=invalid), 422, method="PUT")
        for count, expected in ((None, None), (0, 0), (3, 3), (3, 3), (1, 3), (None, 3)):
            beat = self.ok(route, RUNNER, dict(body, compaction_count=count), method="PUT")
            self.assertEqual(beat["compaction_count"], expected)
            self.assertEqual((beat["charter_revision"], beat["wake_count"]), ("new-charter", 8))
        self.assertEqual(self.ok(route, RUNNER, body, method="PUT")["compaction_count"], 3)

    def test_unconfirmed_launch_wait_is_visible_without_claiming_native_execution(self):
        item_id, execution_id = self.item()
        binding, token, _ = self.register(item_id, execution_id)
        writer = binding["writer"]
        # Both HTTP views expose the reservation, but never call it native execution.
        for projected in (
                self.ok("/v1/operator/executions?kind=open", OWNER)["items"][0],
                self.ok(f"/v1/operator/items/{item_id}", OWNER)["item"]):
            self.assertIn("Native writer launch unconfirmed", projected["wait_reason"])
            self.assertEqual(projected["next_action"], "A Captain confirms the writer session or starts it again")
            self.assertEqual(projected["next_step"]["actor"]["captain_id"], self.captain["id"])
        confirmed = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, {
            "captain_id": self.captain["id"], "writer_id": writer["id"], "session_id": "native"},
            method="PATCH")
        projected = self.ok(f"/v1/operator/items/{item_id}", OWNER)["item"]
        self.assertIsNone(projected["wait_reason"])
        self.assertEqual(projected["next_action"], "The writer drafts the report")
        self.assertEqual(projected["next_step"]["actor"]["kind"], "writer")
        self.assertTrue(projected["next_step"]["actor"]["name"])
        self.assertEqual(confirmed["writer"]["attempt_id"], writer["attempt_id"])
        self.assertEqual(self.ok("/v1/writer", token)["writer"]["id"], writer["id"])
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM writers").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT building FROM writers").fetchone()[0], 1)

    def test_captain_sessions_actions_handoff_and_reconciler_retirement(self):
        item_id, execution_id = self.item()
        binding, _, body = self.register(item_id, execution_id)
        captain = f"/v1/captains/{self.captain['id']}"
        launch = ("s-1", f"phx {item_id[:8]} {body['nonce']}")
        stray = ("s-stray", "phx deadbeef stray")

        def beat(*sessions, state="active", **fields):
            return self.ok(captain, RUNNER, {"charter_revision": "c1", "wake_count": 1, "state": state,
                                             "sessions": [{"id": s, "name": n, "writer_nonce": body["nonce"]}
                                                          if s in ("s-1", "s-old") else {"id": s, "name": n}
                                                          for s, n in sessions], **fields},
                           method="PUT")

        def session_flags():
            return {(entry["kind"], entry["reason"].split()[1]): entry for entry in self.ok("/v1/flags", OWNER)["flags"]
                    if entry["kind"] in ("orphan_session", "duplicate_writer")}

        beat(launch, stray, ("chat-1", "Captain chat"))
        found = session_flags()
        self.assertEqual(set(found), {("orphan_session", "s-stray")})
        first_seen = found["orphan_session", "s-stray"]["first_seen"]
        self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, {
            "captain_id": self.captain["id"], "writer_id": binding["writer"]["id"], "session_id": "s-1"},
            method="PATCH")
        beat(launch, stray, ("s-old", f"phx {item_id[:8]} old-nonce"))
        found = session_flags()
        self.assertEqual(set(found), {("orphan_session", "s-stray"), ("duplicate_writer", "s-old")})
        self.assertEqual(found["orphan_session", "s-stray"]["first_seen"], first_seen)
        self.assertEqual(found["duplicate_writer", "s-old"]["item_id"], item_id)
        beat()
        self.assertEqual(session_flags(), {})

        self.ok(f"/v1/items/{item_id}/captain-actions", RUNNER, {
            "captain_id": self.captain["id"], "action": "launched", "reason": "Queued with no writer"}, 201)
        events = self.ok(f"/v1/operator/executions/{execution_id}/timeline", OWNER)["events"]
        self.assertTrue(any(event["event"] == "captain_action" and event["reason"].endswith(
            "launched: Queued with no writer") for event in events))
        (action,) = [entry for entry in self.ok(f"/v1/items/{item_id}/executions/{execution_id}/timeline", OWNER)
                     if entry["event"] == "captain_action"]
        self.assertEqual(action["details"]["action"], "launched")

        pending, _ = self.item()
        intent, _, _ = self.register(pending, self.ok(f"/v1/items/{pending}", OWNER)["execution"]["id"])
        ending = beat(state="ending", handoff_note="Watch the pending launch")
        self.assertIsNotNone(ending["ending_at"])
        self.assertEqual([entry["writer_id"] for entry in ending["open_intents"]], [intent["writer"]["id"]])
        self.assertEqual(beat(state="ending")["ending_at"], ending["ending_at"])
        beat(("s-next", f"phx captain {self.captain['id'][:8]}"), state="ending")
        self.assertEqual(session_flags(), {})
        self.ok(captain, RUNNER, {"charter_revision": "c1", "wake_count": 1, "state": "active"}, 409, method="PUT")
        successor = self.ok("/v1/captains", RUNNER, {"session_ref": "chat-2", "charter_revision": "c1",
                                                     "parent_id": self.captain["id"]}, 201)
        self.assertEqual(self.ok(captain, OWNER)["successors"], [successor["id"]])
        self.ok(f"/v1/items/{item_id}/captain-actions", RUNNER, {
            "captain_id": self.captain["id"], "action": "noted", "reason": "x"}, 201)
        beat(state="ended")
        self.ok(f"/v1/items/{item_id}/captain-actions", RUNNER, {
            "captain_id": self.captain["id"], "action": "noted", "reason": "x"}, 409)

        self.ok("/v1/reconcilers/r-1/heartbeat", RUNNER, method="POST")
        with write_transaction(self.path) as db:
            db.execute("UPDATE reconciler_heartbeats SET last_seen=?",
                       ((datetime.now(UTC) - timedelta(days=1)).isoformat(),))
        self.assertIn("reconciler_stale", {entry["kind"] for entry in self.ok("/v1/flags", OWNER)["flags"]})
        self.assertEqual(self.ok("/v1/reconcilers/r-1", RUNNER, method="DELETE"), {"runner_id": "r-1", "retired": True})
        self.assertEqual(self.ok("/v1/reconcilers/r-1", RUNNER, method="DELETE")["retired"], False)
        self.assertNotIn("reconciler_stale", {entry["kind"] for entry in self.ok("/v1/flags", OWNER)["flags"]})

    def test_runtime_verified_alias_reconciles_a_registered_captain_session(self):
        app_id = "6a84f054-0000-4000-8000-000000000001"
        captain = self.ok("/v1/captains", RUNNER, {
            "session_ref": f"ghapp://sessions/{app_id}", "charter_revision": "c1"}, 201)

        def orphans(*sessions):
            self.ok(f"/v1/captains/{captain['id']}", RUNNER, {
                "charter_revision": "c1", "wake_count": 1, "state": "active", "sessions": list(sessions)},
                method="PUT")
            return {entry["reason"].split()[1] for entry in self.ok("/v1/flags", OWNER)["flags"]
                    if entry["kind"] == "orphan_session"}

        def session(id, runtime="copilot-app", *aliases):
            return {"id": id, "name": "Captain chat", "runtime": runtime, "aliases": list(aliases)}

        self.assertEqual(orphans(session("native", "copilot-app"), session("stray")), {"native", "stray"})
        self.assertEqual(orphans(session("native", "copilot-app", app_id), session("stray", "copilot-app", "chat-9")),
                         {"stray"})
        self.assertEqual(orphans(session("native", "copilot-app", f"ghapp://sessions/{app_id}")), set())
        self.assertEqual(orphans(session("native", "copilot-app", app_id.upper(),
                                         f"ghapp://sessions/{app_id}")), set())
        self.assertEqual(orphans(session("native", "codex", app_id)), {"native"})
        self.assertEqual(orphans(session("native", "copilot-app", f"codex://threads/{app_id}")), {"native"})
        self.assertEqual(orphans(session("native", "copilot-app", app_id), session("other", "copilot-app", app_id)),
                         {"native", "other"})
        self.assertEqual(orphans(session("native", "copilot-app", app_id),
                                  session("other", "copilot-app", app_id.upper())), {"native", "other"})
        self.assertEqual(orphans(session("native", "copilot-app", app_id), session(app_id, "copilot-app")),
                         {"native"})
        self.assertEqual(orphans(session(app_id.upper(), "copilot-app")), set())
        self.assertEqual(orphans(session(app_id.upper(), "codex")), {app_id.upper()})
        writer_id = "6a84f054-0000-4000-8000-000000000002"
        item, execution = self.item()
        binding, _, _ = self.register(item, execution, runtime="copilot-app")
        self.ok(f"/v1/items/{item}/executions/{execution}/writer", RUNNER, {
            "captain_id": self.captain["id"], "writer_id": binding["writer"]["id"], "session_id": writer_id},
            method="PATCH")
        self.assertEqual(orphans(session(writer_id.upper(), "copilot-app")), set())
        self.assertEqual(orphans(session(writer_id.upper(), "codex")), {writer_id.upper()})
        self.ok(f"/v1/captains/{captain['id']}", RUNNER, {
            "charter_revision": "c1", "wake_count": 1, "state": "active",
            "sessions": [session("native", "copilot-app", "native")]}, 422, method="PUT")

    def test_task_first_inventory_uses_full_nonce_not_duplicate_titles(self):
        first_item, first_execution = self.item()
        second_item, second_execution = self.item()
        first, _, _ = self.register(first_item, first_execution, nonce="abcdef" + "1" * 16)
        second, _, _ = self.register(second_item, second_execution, nonce="abcdef" + "2" * 16)
        name = "Fix recovery [phx]"
        sessions = [
            {"id": "first", "name": name, "writer_nonce": first["writer"]["nonce"]},
            {"id": "second", "name": name, "writer_nonce": second["writer"]["nonce"]},
            {"id": "unknown", "name": name},
            {"id": "title-only", "name": f"phx {first_item[:8]} {first['writer']['nonce']} [phx]"},
            {"id": "old-title-only", "name": f"phx {first_item[:8]} {first['writer']['nonce']}"},
            {"id": "ended", "name": f"phx {first_item[:8]} {first['writer']['nonce']}",
             "writer_nonce": "abcdef" + "3" * 16},
        ]

        def beat():
            return self.ok(f"/v1/captains/{self.captain['id']}", RUNNER, {
                "charter_revision": "c1", "wake_count": 1, "state": "active", "sessions": sessions},
                method="PUT")

        def found():
            return {(entry["kind"], entry["reason"].split()[1]): entry
                    for entry in self.ok("/v1/flags", OWNER)["flags"]
                    if entry["kind"] in ("orphan_session", "duplicate_writer")}

        reported = beat()["sessions"]
        self.assertEqual(reported[0]["writer_nonce"], first["writer"]["nonce"])
        self.assertEqual(set(found()), {
            ("orphan_session", "unknown"), ("orphan_session", "ended"), ("orphan_session", "title-only"),
            ("orphan_session", "old-title-only")})
        self.ok(f"/v1/items/{first_item}/executions/{first_execution}/writer", RUNNER, {
            "captain_id": self.captain["id"], "writer_id": first["writer"]["id"], "session_id": "first"},
            method="PATCH")
        sessions[0]["name"] = "Renamed without any marker"
        sessions[1]["name"] = "Also renamed"
        sessions.append({"id": "duplicate", "name": "Different task words",
                         "writer_nonce": first["writer"]["nonce"]})
        beat()
        result = found()
        self.assertEqual(set(result), {
            ("orphan_session", "unknown"), ("orphan_session", "ended"),
            ("orphan_session", "title-only"), ("orphan_session", "old-title-only"),
            ("duplicate_writer", "duplicate")})
        self.assertEqual(result["duplicate_writer", "duplicate"]["item_id"], first_item)
        self.assertEqual(result["duplicate_writer", "duplicate"]["execution_id"], first_execution)
        self.assertEqual(beat()["sessions"][0]["first_seen"], reported[0]["first_seen"])

    def test_new_inventory_metadata_supersedes_an_older_captains_name_only_report(self):
        item_id, execution_id = self.item()
        binding, _, _ = self.register(item_id, execution_id)
        name = "Fix recovery [phx]"
        older = self.ok(f"/v1/captains/{self.captain['id']}", RUNNER, {
            "charter_revision": "c1", "wake_count": 1, "state": "active",
            "sessions": [{"id": "lost-launch", "name": name}]}, method="PUT")
        successor = self.ok("/v1/captains", RUNNER, {
            "session_ref": "successor", "charter_revision": "c1"}, 201)
        self.ok(f"/v1/captains/{successor['id']}", RUNNER, {
            "charter_revision": "c1", "wake_count": 1, "state": "active",
            "sessions": [{"id": "lost-launch", "name": name, "writer_nonce": binding["writer"]["nonce"]}]},
            method="PUT")
        self.assertFalse(any(entry["kind"] in ("orphan_session", "duplicate_writer")
                             for entry in self.ok("/v1/flags", OWNER)["flags"]))
        self.ok(f"/v1/captains/{self.captain['id']}", RUNNER, {
            "charter_revision": "c1", "wake_count": 2, "state": "active",
            "sessions": [{"id": "lost-launch", "name": name}]}, method="PUT")
        self.assertFalse(any(entry["kind"] in ("orphan_session", "duplicate_writer")
                             for entry in self.ok("/v1/flags", OWNER)["flags"]))
        self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, {
            "captain_id": self.captain["id"], "writer_id": binding["writer"]["id"], "session_id": "actual"},
            method="PATCH")
        duplicate = next(entry for entry in self.ok("/v1/flags", OWNER)["flags"]
                         if entry["kind"] == "duplicate_writer")
        self.assertEqual(duplicate["first_seen"], older["sessions"][0]["first_seen"])

    def test_held_action_requires_reason_and_appears_as_board_and_item_wait(self):
        item_id, execution_id = self.item()
        action = {"captain_id": self.captain["id"], "action": "held"}
        route = f"/v1/items/{item_id}/captain-actions"
        self.ok(route, RUNNER, action, 422)
        self.ok(route, RUNNER, dict(action, reason="  "), 422)
        self.ok(route, None, dict(action, reason="Charter lane order"), 401)
        held = self.ok(route, RUNNER, dict(action, reason="Charter lane order"), 201)
        self.assertEqual(held["version"], self.version(item_id))
        board = "/v1/operator/executions"
        timeline = f"{board}/{execution_id}/timeline"
        for row in (self.ok(board, OWNER)["items"][0], self.ok(timeline, OWNER)["item"]):
            self.assertEqual(row["wait_reason"], "Charter lane order")
            self.assertEqual(row["next_action"], "The Captain releases the hold or starts it")
            self.assertEqual(row["next_step"]["summary"], "A Captain is holding this item: Charter lane order")
        self.ok(route, RUNNER, dict(action, reason="Charter max_writers=1"), 201)
        self.assertEqual(self.ok(timeline, OWNER)["item"]["wait_reason"], "Charter max_writers=1")
        self.ok(route, RUNNER, dict(action, action="released", reason="Capacity available"), 201)
        self.assertIsNone(self.ok(timeline, OWNER)["item"]["wait_reason"])


if __name__ == "__main__":
    unittest.main()
