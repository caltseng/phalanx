from argparse import ArgumentParser, Namespace
from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
import json
from secrets import token_urlsafe
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from phalanx import shift, store, work_cli
from phalanx.api_client import APIClient, APIError
from phalanx.store import connect, initialize, write_transaction
from phalanx.transitions import item_branch

from cli_runner import run_cli
from test_bootstrap import OWNER, RUNNER, SharedServerFixture, digest, encode
from writer_fixture import WriterFixture


STAGES = ["report_drafting", "report_review", "report_storage"]
HEAD, OTHER, BASE, MERGE = "a" * 40, "b" * 40, "c" * 40, "d" * 40
PR_URL = "https://github.com/e/r/pull/7"


class WriterTest(WriterFixture, SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.request("/v1/repositories", OWNER, {"id": "repo", "remote": "https://github.com/e/r.git"})[0], 200)
        self.captain = self.ok("/v1/captains", RUNNER, {
            "session_ref": "chat-1", "charter_revision": "c1",
            "pickup": {"repositories": {"repo": None}}}, 201)

    def ok(self, path, token, body=None, code=200, **options):
        status, response = self.request(path, token, body, **options)
        self.assertEqual(status, code, response)
        return response

    def item(self):
        item = self.ok("/v1/items", OWNER, {"repository_id": "repo", "goal": "Write it", "target": "report"}, 201)
        return item["id"], item["execution"]["id"]


    def version(self, item_id):
        return self.ok(f"/v1/items/{item_id}", OWNER)["execution"]["version"]

    def register(self, item_id, execution_id, *, token=None, nonce=None, captain=None, code=200, **fields):
        token = token or token_urlsafe(32)
        body = self.registration(
            {"version": self.version(item_id)}, token, **{
                "captain_id": captain or self.captain["id"], "runtime": "any-runtime",
                "nonce": nonce or token_urlsafe(16), **fields})
        response = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, body, code)
        return response, token, body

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
                              "runtime": "any-runtime"}],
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
            db.execute("UPDATE dispatch_settings SET paused=1")
        attempt = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual(attempt["state"]["status"], "running")
        self.assertIsNotNone(attempt["writer"]["attempt_id"])
        following = self.submit(token, attempt, report_markdown="# Continue while paused\n")
        self.assertEqual((following["state"]["stage"], following["state"]["status"]), ("report_review", "running"))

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

    def pr_item(self, target, **fields):
        item = self.ok("/v1/items", OWNER, {"repository_id": "repo", "goal": "Fix it", "target": target,
                                             **fields}, 201)
        return item["id"], item["execution"]["id"]

    def capacity(self, token, phase, head=HEAD):
        current = self.ok("/v1/writer", token)
        return self.ok("/v1/writer/capacity", token, {
            "phase": phase, "expected_revision": current["writer"]["capacity_revision"],
            **({"handoff_head": head} if phase == "delivering" else {})})

    def withdraw_binding(self, binding):
        return self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/writer/withdraw",
                       RUNNER, {"captain_id": binding["writer"]["captain_id"],
                                "writer_id": binding["writer"]["id"], "reason": "never launched"})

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
            return self.request(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, bodies[index])
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(launch, range(8)))
        self.assertEqual(sorted(code for code, _ in results), [200] * 5 + [409] * 3)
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


    def publish(self, target, **fields):
        """Carry a writer-bound PR item through development and self-review to publication."""
        item_id, execution_id = self.pr_item(target, **fields)
        binding, token, _ = self.register(item_id, execution_id)
        binding = self.submit(token, binding, candidate=HEAD)
        self.assertEqual((binding["state"]["stage"], binding["state"]["status"]), ("self_review", "running"))
        binding = self.submit(token, binding, reviewed_candidate=HEAD)
        self.assertEqual((binding["state"]["stage"], binding["state"]["status"]), ("publication", "running"))
        return binding, token

    def observe(self, binding, code=200, *, checks="satisfied", **pull):
        pull = {"number": 7, "state": "open", "merged": False, "draft": False,
                "head_ref": item_branch(binding["item_id"]), "head_sha": HEAD, "base_ref": "main",
                "base_sha": BASE, **pull}
        body = {"observed_at": datetime.now(UTC).isoformat(), "pr": pull, "target_base": "main",
                **({"checks": checks} if pull["state"] == "open" else {})}
        self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/github-observation", RUNNER,
                body, code)
        return self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"]

    def steer(self, binding, target, code=200, **fields):
        response = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}", OWNER,
                           {"expected_version": binding["version"], "target": target, **fields},
                           code, method="PATCH")
        if code == 200:
            response["execution"]["item_id"] = binding["item_id"]
        return response

    def test_queued_target_steering_preserves_output_type_and_versions(self):
        item_id, execution_id = self.pr_item("ready_for_check_in")
        binding = dict(self.ok(f"/v1/items/{item_id}", OWNER)["execution"], item_id=item_id)
        self.steer(binding, "report", code=409)
        changed = self.steer(binding, "checked_in", steered_by="captain")
        self.assertEqual((changed["target"], changed["execution"]["state"]["target"]),
                         ("checked_in", "checked_in"))
        self.steer(binding, "ready_for_check_in", code=409)
        changed = self.steer(changed["execution"], "ready_for_check_in")
        self.assertEqual(changed["target"], "ready_for_check_in")
        report_id, _ = self.item()
        report = dict(self.ok(f"/v1/items/{report_id}", OWNER)["execution"], item_id=report_id)
        self.steer(report, "checked_in", code=409)
        self.steer(report, "ready_for_check_in", code=409)
        binding, token, _ = self.register(item_id, execution_id)
        self.steer(binding, "checked_in")
        binding = self.ok("/v1/writer", token)
        reviewed = self.submit(token, binding, candidate=HEAD)
        self.assertEqual((reviewed["state"]["stage"], reviewed["state"]["target"]),
                         ("self_review", "checked_in"))

    def test_delivery_target_steering_records_actor_and_completed_ready_requires_rerun(self):
        binding, token = self.publish("ready_for_check_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.steer(binding, "report", code=409)
        self.steer(binding, "checked_in", code=409, goal="Not a target-only edit")
        for target, actor in (("checked_in", "captain"), ("ready_for_check_in", "owner")):
            before = binding["state"]["target"]
            changed = self.steer(binding, target, steered_by=actor)
            binding = changed["execution"]
            self.assertEqual((changed["target"], binding["state"]["target"]), (target, target))
            self.assertEqual((binding["state"]["stage"], binding["state"]["status"]),
                             ("delivery", "waiting_for_external"))
            timeline = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/timeline", OWNER)
            self.assertEqual(timeline[-1]["event"], "steer")
            self.assertEqual(timeline[-1]["details"],
                             {"before": {"target": before}, "after": {"target": target}, "steered_by": actor,
                              "actor": "owner"})
        done = dict(self.observe(binding), item_id=binding["item_id"])
        self.assertEqual(done["state"]["status"], "completed")
        self.steer(done, "checked_in", code=409)
        rerun = self.ok(f"/v1/items/{done['item_id']}/executions/{done['id']}/rerun", OWNER,
                        {"expected_version": done["version"], "target": "checked_in"})
        self.assertNotEqual(rerun["id"], done["id"])
        self.assertEqual(rerun["state"]["target"], "checked_in")

    def test_delivery_criteria_steering_is_owner_versioned_audited_and_preserves_writer(self):
        original = ["Timing target: 5 seconds", "No data loss"]
        criteria = ["Ordinary timing target: 5 seconds; measured 7 seconds after two rounds; "
                    "Captain tracks follow-up profiling", "No data loss"]
        for mode in ("ready", "draft"):
            with self.subTest(mode=mode):
                publication, token = self.publish(
                    "checked_in", acceptance_criteria=original, publication_mode=mode)
                delivery = self.submit(token, publication, pr_url=PR_URL)
                if mode == "ready":
                    self.capacity(token, "building")
                    delivery = self.ok("/v1/writer", token)
                route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
                payload = {"expected_version": delivery["version"],
                           "acceptance_criteria": criteria, "steered_by": "captain"}
                key = f"criteria-{mode}"
                headers = {"Idempotency-Key": key}
                for forbidden in (RUNNER, token):
                    self.ok(route, forbidden, payload, 403, method="PATCH", headers=headers)
                changed = self.ok(route, OWNER, payload, method="PATCH", headers=headers)
                self.assertEqual(self.ok(route, OWNER, payload, method="PATCH", headers=headers), changed)
                self.ok(route, OWNER, payload, 409, method="PATCH",
                        headers={"Idempotency-Key": f"{key}-stale"})
                self.assertEqual(changed["acceptance_criteria"], criteria)
                self.assertEqual(changed["execution"]["version"], delivery["version"] + 1)
                self.assertEqual(changed["execution"]["state"], delivery["state"])
                current = self.ok("/v1/writer", token)
                self.assertEqual(current["writer"], delivery["writer"])
                self.assertEqual(current["state"], delivery["state"])
                timeline = self.ok(route + "/timeline", OWNER)
                self.assertEqual(timeline[-1]["event"], "steer")
                self.assertEqual(timeline[-1]["details"], {
                    "before": {"acceptance_criteria": original},
                    "after": {"acceptance_criteria": criteria}, "steered_by": "captain",
                    "actor": "owner"})

    def test_ordinary_missed_target_records_matched_evidence_and_delivers_after_budget(self):
        criteria = ["Ordinary aspirational latency target: 2 seconds; two optimization rounds",
                    "Correctness, exact-head independent review and required CI remain hard"]
        item_id, execution_id = self.pr_item("checked_in", acceptance_criteria=criteria)
        binding, token, _ = self.register(item_id, execution_id)
        reviewed = self.submit(token, binding, candidate=HEAD)
        evidence = ("Same 326 test IDs in manifest sha256:" + "e" * 64
                    + "; Windows/Python 3.14; baseline 5.0s; round 1 3.8s; round 2 3.1s. "
                    "Remaining ordinary miss 1.1s; not met. Captain follow-up: profile CLI startup. "
                    "Owner's current direction: check in ordinary improvements, no redundant approval.")
        publication = self.submit(token, reviewed, reviewed_candidate=HEAD, review_notes=evidence)
        delivery = self.submit(token, publication, pr_url=PR_URL)
        route = f"/v1/items/{item_id}/executions/{execution_id}"
        timeline = self.ok(route + "/timeline", OWNER)
        self.assertIn(evidence, [event["details"].get("review_notes") for event in timeline])
        self.assertEqual(self.ok(f"/v1/items/{item_id}", OWNER)["acceptance_criteria"], criteria)
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        self.assertFalse(delivery["writer"]["building"])
        self.assertEqual(self.observe(delivery, checks="waiting")["state"]["status"], "waiting_for_external")
        self.assertEqual(self.observe(delivery)["state"]["status"], "waiting_for_external")
        merged = self.observe(delivery, state="closed", merged=True, merge_commit=MERGE,
                              merge_method="merge",
                              merged_at=datetime.now(UTC).isoformat())
        self.assertEqual(merged["state"]["status"], "completed")

    def test_delivery_hard_contract_question_is_visible_and_owner_reply_resumes_same_writer(self):
        publication, token = self.publish(
            "checked_in", acceptance_criteria=["Explicit hard resource contract: peak memory <= 1 GiB"])
        delivery = self.submit(token, publication, pr_url=PR_URL)
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        parser = ArgumentParser()
        work_cli.add_work_command(parser.add_subparsers())
        args = parser.parse_args([
            "work", "question", "Owner: explicit 1 GiB memory contract missed at 1.2 GiB after two rounds",
            "--option", "Keep contract; optimize memory", "--option", "Approve specified revised contract",
            "--handoff", "Same workload and test manifest; baseline 1.5 GiB, rounds 1.3/1.2 GiB. "
            "Resume this writer on versioned owner reply; preserve all other hard gates."])
        with patch.object(work_cli, "credential", return_value=(self.url, token)), patch("builtins.print") as output:
            work_cli.run_work(args)
        asked = json.loads(output.call_args.args[0])
        self.assertEqual((asked["state"]["stage"], asked["state"]["status"]),
                         ("delivery", "waiting_for_input"))
        self.assertEqual(asked["state"]["wait"]["trigger"], "owner reply")
        self.assertEqual(asked["writer"], delivery["writer"])
        inbox = self.ok("/v1/owner/inbox", OWNER)
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0]["question"]["prompt"], args.prompt)
        self.assertEqual(inbox[0]["question"]["options"], args.options)
        self.assertEqual(inbox[0]["question"]["handoff"], args.handoff)
        payload = {"attempt_id": None, "stage": "delivery", "outcome": "needs_input",
                   "expected_version": delivery["version"], "question": inbox[0]["question"]}
        headers = {"Idempotency-Key": f"{delivery['id']}-question-{delivery['version']}"}
        self.assertEqual(self.ok(route + "/result", token, payload, headers=headers), asked)
        self.ok(route + "/result", token, {**payload, "expected_version": asked["version"]}, 409)
        with connect(self.path) as db:
            event = db.execute(
                "SELECT attempt_id, details_json FROM transition_history WHERE execution_id=? AND version=?",
                (delivery["id"], asked["version"]),
            ).fetchone()
            self.assertIsNone(event["attempt_id"])
            self.assertEqual(json.loads(event["details_json"])["writer_id"], delivery["writer"]["id"])
        board = self.ok(f"/v1/operator/executions/{delivery['id']}/timeline", OWNER)
        self.assertEqual(board["question"], inbox[0]["question"])
        self.assertEqual(self.observe(delivery)["state"]["status"], "waiting_for_input")
        with patch.object(work_cli, "credential", return_value=(self.url, token)):
            with self.assertRaisesRegex(ValueError, "An attempt ID is required"):
                work_cli.run_work(args)
        self.assertEqual(self.ok("/v1/writer", token)["version"], asked["version"])
        answer = {"expected_version": asked["version"], "answer": "Keep the hard contract; optimize memory"}
        self.ok(route + "/reply", token, answer, 403, headers={"Idempotency-Key": "writer-answer"})
        self.ok(route + "/reply", OWNER, answer, headers={"Idempotency-Key": "owner-answer"})
        resumed = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual(resumed["writer"]["id"], delivery["writer"]["id"])
        self.assertIsNotNone(resumed["writer"]["attempt_id"])
        self.assertEqual(resumed["last_reply"]["answer"], answer["answer"])
        self.assertEqual(resumed["state"]["stage"], "delivery")
        self.assertFalse(resumed["writer"]["building"])
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        waiting = self.submit(token, resumed)
        self.assertEqual(waiting["state"]["status"], "waiting_for_external")
        self.assertIsNone(waiting["writer"]["attempt_id"])
        self.assertEqual(self.ok(f"/v1/items/{delivery['item_id']}", OWNER)["acceptance_criteria"],
                         ["Explicit hard resource contract: peak memory <= 1 GiB"])

    def test_uncovered_repository_work_is_surfaced_in_owner_inbox(self):
        self.assertEqual(self.request("/v1/repositories", OWNER, {"id": "other", "remote": "https://github.com/e/o.git"})[0], 200)
        captain = f"/v1/captains/{self.captain['id']}"
        beat = {"charter_revision": "c1", "wake_count": 1, "state": "active"}
        covered = self.ok("/v1/items", OWNER, {"repository_id": "repo", "goal": "Covered"}, 201)
        self.assertNotIn("warnings", covered)
        self.assertEqual(covered["execution"]["state"]["status"], "queued")
        filed = self.ok("/v1/items", OWNER, {"repository_id": "other", "goal": "Uncovered"}, 201)
        self.assertIn("outside every live Captain's charter scope", filed["warnings"][0])
        self.assertEqual(filed["execution"]["state"]["status"], "waiting_for_input")
        inbox = self.ok("/v1/owner/inbox", OWNER)
        self.assertEqual([entry["item_id"] for entry in inbox], [filed["id"]])
        self.assertIn("Extend a Captain charter", inbox[0]["question"]["prompt"])
        self.assertEqual(inbox[0]["wait"]["trigger"], "owner reply")
        route = f"/v1/items/{filed['id']}/executions/{filed['execution']['id']}"
        self.ok(route + "/reply", OWNER, {"expected_version": filed["execution"]["version"], "answer": "Extending"},
                headers={"Idempotency-Key": "coverage-reply"})
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        self.ok(captain, RUNNER, {**beat, "pickup": {"repositories": {"repo": None, "other": None}}}, method="PUT")
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        self.ok(captain, RUNNER, {**beat, "wake_count": 2, "pickup": {"repositories": {"repo": None}}}, method="PUT")
        inbox = self.ok("/v1/owner/inbox", OWNER)
        self.assertEqual([entry["item_id"] for entry in inbox], [filed["id"]])
        self.assertEqual(self.ok(f"/v1/items/{covered['id']}", OWNER)["execution"]["state"]["status"], "queued")

    def test_attempt_free_question_cannot_bypass_attempt_stage_version_or_stop_fences(self):
        publication, token = self.publish("checked_in")
        route = f"/v1/items/{publication['item_id']}/executions/{publication['id']}"
        body = {"stage": "delivery", "outcome": "needs_input",
                "expected_version": publication["version"],
                "question": {"prompt": "Owner authority missing: choose grant or defer",
                             "options": ["Grant scoped authority", "Defer"],
                             "handoff": "Resume the same writer after owner reply"}}
        self.ok(route + "/result", token, body, 409)
        delivery = self.submit(token, publication, pr_url=PR_URL)
        self.ok(route + "/result", token, body, 409)
        body["expected_version"] = delivery["version"]
        self.ok(route + "/result", OWNER, body, 403)
        self.ok(route + "/result", RUNNER, body, 403)
        self.ok(route + "/result", token, {**body, "outcome": "succeeded", "question": None}, 422)
        _, other_token, _ = self.register(*self.item())
        self.ok(route + "/result", other_token, body, 403)
        self.ok(route + "/result", token, {**body, "stage": "publication"}, 422)
        stopped = self.ok(route + "/cancel", OWNER,
                          {"expected_version": delivery["version"], "reason": "Owner stop"})
        self.ok(route + "/result", token, {**body, "expected_version": stopped["version"]}, 409)
        self.assertEqual(self.ok("/v1/writer", token)["state"], stopped["state"])

    def test_delivery_input_wait_cancel_and_failure_retain_writer_until_stop_or_verified_merge(self):
        for action, disposition in (("cancel", "cancelled"), ("close-failure", "failed")):
            with self.subTest(action=action):
                publication, token = self.publish("checked_in")
                delivery = self.submit(token, publication, pr_url=PR_URL)
                asked = self.submit(token, delivery, outcome="needs_input", question={
                    "prompt": "Owner authority missing: choose grant or defer",
                    "options": ["Grant scoped authority", "Defer"],
                    "handoff": "Resume this same writer after the owner reply"})
                route = f"/v1/items/{asked['item_id']}/executions/{asked['id']}"
                stopped = self.ok(route + "/" + action, OWNER,
                                  {"expected_version": asked["version"], "reason": "Owner stop"})
                self.assertEqual((stopped["state"]["status"], stopped["state"]["stopping"],
                                  stopped["state"]["pending_output"]),
                                 ("waiting_for_external", disposition, None))
                current = self.ok("/v1/writer", token)
                self.assertEqual(current["writer"], asked["writer"])
                self.register(asked["item_id"], asked["id"], code=409)
                if action == "cancel":
                    withdrawn = self.ok(route + "/writer/withdraw", RUNNER, {
                        "captain_id": self.captain["id"], "writer_id": asked["writer"]["id"],
                        "stopped": True, "reason": "Exact native writer stopped; effects reconciled"})
                    self.assertEqual(withdrawn["state"]["pending_output"], "cancelled")
                    self.assertIsNotNone(withdrawn["writer"]["ended_at"])
                    self.ok("/v1/writer", token, code=401)
                else:
                    merged = self.observe(delivery, state="closed", merged=True, merge_commit=MERGE)
                    self.assertEqual(merged["state"]["status"], "completed")
                    self.assertEqual(merged["state"]["final_output"]["merge_commit"], MERGE)
                    self.ok("/v1/writer", token, code=401)

    def test_delivery_criteria_steering_refuses_mixed_active_stopping_and_terminal_work(self):
        publication, token = self.publish("ready_for_check_in")
        route = f"/v1/items/{publication['item_id']}/executions/{publication['id']}"
        payload = {"expected_version": publication["version"], "acceptance_criteria": ["Updated"]}
        self.ok(route, OWNER, payload, 409, method="PATCH")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        payload["expected_version"] = delivery["version"]
        for fields in ({"goal": "Different work"}, {"target": "checked_in"},
                       {"dependencies": []}, {"acceptance_criteria": None}):
            self.ok(route, OWNER, {**payload, **fields}, 409, method="PATCH")
        self.assertEqual(self.ok("/v1/writer", token)["version"], delivery["version"])
        completed = self.observe(delivery)
        payload["expected_version"] = completed["version"]
        self.ok(route, OWNER, payload, 409, method="PATCH")

        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        stopping = self.ok(route + "/cancel", OWNER,
                           {"expected_version": delivery["version"], "reason": "Owner stop"})
        self.ok(route, OWNER, {"expected_version": stopping["version"],
                              "acceptance_criteria": ["Updated"]}, 409, method="PATCH")

    def test_steered_check_in_waits_for_required_checks_and_records_the_merge(self):
        binding, token = self.publish("ready_for_check_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        binding = self.steer(binding, "checked_in")["execution"]
        for checks in ("failed", "waiting"):
            waiting = self.observe(binding, checks=checks)
            self.assertEqual((waiting["state"]["stage"], waiting["state"]["status"]),
                             ("delivery", "waiting_for_external"))
            self.assertIsNone(waiting["state"]["ready_revision"])
            self.assertIsNone(waiting["state"]["final_output"])
        ready = self.observe(binding)
        self.assertEqual(ready["state"]["status"], "waiting_for_external")
        self.assertEqual(ready["state"]["ready_revision"], {"head": HEAD, "base": BASE})
        merged = self.observe(binding, state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual((merged["state"]["status"], merged["state"]["target"]), ("completed", "checked_in"))
        self.assertEqual(merged["state"]["final_output"]["merge_commit"], MERGE)
        self.ok("/v1/writer", token, code=401)

    def test_writer_publishes_and_any_merge_delivers(self):
        binding, token = self.publish("checked_in")
        result = f"/v1/items/{binding['item_id']}/executions/{binding['id']}/result"
        body = {"attempt_id": binding["writer"]["attempt_id"], "stage": "publication",
                "expected_version": binding["version"], "outcome": "succeeded"}
        self.ok(result, token, body, 409)
        self.ok(result, token, dict(body, pr_url="https://github.com/other/r/pull/7"), 409)
        self.assertEqual(self.observe(binding)["version"], binding["version"])
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.assertEqual((binding["state"]["stage"], binding["state"]["status"], binding["writer"]["attempt_id"]),
                         ("delivery", "waiting_for_external", None))
        self.assertEqual(self.observe(binding, draft=True)["state"]["primary_pr"], PR_URL)
        ready = self.observe(binding)
        self.assertEqual((ready["state"]["status"], ready["state"]["ready_revision"]),
                         ("waiting_for_external", {"head": HEAD, "base": BASE}))
        self.assertEqual(self.observe(binding)["version"], ready["version"])
        self.observe(binding, number=8, code=409)
        # A squash merge has a fresh commit and a pushed fix moved the head: GitHub wins.
        self.observe(binding, state="open", merge_method="merge", code=422)
        merged = self.observe(binding, state="closed", merged=True, head_sha=OTHER, merge_commit=MERGE,
                              merge_method="squash_or_rebase", merged_at="2026-11-24T06:33:57Z")
        self.assertEqual((merged["state"]["status"], merged["state"]["candidate"]), ("completed", OTHER))
        output = merged["state"]["final_output"]
        self.assertEqual((output["merge_commit"], output["merge_method"], output["revision"]["head"]),
                         (MERGE, "squash_or_rebase", OTHER))
        self.assertTrue(output["merged_at"].startswith("2026-11-24T06:33:57"))
        self.ok("/v1/writer", token, code=401)

    def test_delivery_stop_waits_for_the_registered_writer_without_an_attempt(self):
        for action, disposition in (("cancel", "cancelled"), ("close-failure", "failed")):
            with self.subTest(action=action):
                binding, token = self.publish("checked_in")
                binding = self.submit(token, binding, pr_url=PR_URL)
                route = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
                writer = binding["writer"]
                self.ok(route + "/writer", RUNNER, {
                    "captain_id": self.captain["id"], "writer_id": writer["id"],
                    "session_id": f"delivery-{action}",
                }, method="PATCH")
                stopping = self.ok(route + "/" + action, OWNER, {
                    "expected_version": binding["version"], "reason": "Stop delivery",
                })
                self.assertEqual((stopping["state"]["status"], stopping["state"]["stopping"]),
                                 ("waiting_for_external", disposition))
                self.assertIsNone(stopping["state"]["final_output"])
                self.assertIsNone(self.ok("/v1/writer/attempt", token, method="POST")["writer"]["attempt_id"])
                self.assertEqual(self.observe(binding)["version"], stopping["version"])
                self.assertEqual(self.observe(binding, state="closed", merged=True, base_ref="other",
                                              merge_commit=MERGE)["version"], stopping["version"])
                self.register(binding["item_id"], binding["id"], replaces=writer["id"],
                              replaced_stopped=True, code=409)
                withdrawal = {"captain_id": self.captain["id"], "writer_id": writer["id"],
                              "reason": "Session stopped; PR effects reconciled"}
                self.ok(route + "/writer/withdraw", RUNNER, withdrawal, 409)
                ended = self.ok(route + "/writer/withdraw", RUNNER, dict(withdrawal, stopped=True))
                self.assertEqual((ended["state"]["stopping"], ended["state"]["pending_output"],
                                  ended["writer"]["state"]), (None, disposition, "ended"))
                closed = self.wait_execution(binding["item_id"], disposition)
                self.assertEqual(closed["state"]["status"], disposition)
                markdown = self.ok(route + "/report", OWNER)
                self.assertIn("Stop delivery", markdown)
                self.assertIn(PR_URL, markdown)
                self.ok("/v1/writer", token, code=401)

    def test_a_verified_delivery_merge_wins_over_a_pending_stop(self):
        for action in ("cancel", "close-failure"):
            with self.subTest(action=action):
                binding, token = self.publish("checked_in")
                binding = self.submit(token, binding, pr_url=PR_URL)
                route = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
                self.ok(route + "/" + action, OWNER, {
                    "expected_version": binding["version"], "reason": "Stop raced with merge",
                })
                merged = self.observe(binding, state="closed", merged=True, merge_commit=MERGE,
                                      merge_method="merge", merged_at="2026-11-24T21:00:00Z")
                self.assertEqual((merged["state"]["status"], merged["state"]["stopping"],
                                  merged["state"]["pending_output"]), ("completed", None, None))
                self.assertEqual(merged["state"]["final_output"]["merge_commit"], MERGE)
                self.assertEqual(merged["state"]["final_output"]["url"], PR_URL)
                self.assertEqual(self.observe(binding, state="closed", merged=True,
                                              merge_commit=MERGE, code=409)["version"], merged["version"])
                self.ok("/v1/writer", token, code=401)

    def test_stopped_delivery_rework_releases_only_its_own_allocation(self):
        other, other_token, _ = self.register(*self.item())
        binding, token = self.publish("checked_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.capacity(token, "building")
        self.capacity(token, "delivering", head=OTHER)
        self.capacity(token, "building")
        route = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
        self.ok(route + "/cancel", OWNER, {
            "expected_version": binding["version"], "reason": "Stop local PR rework"})
        withdrawal = {"captain_id": self.captain["id"], "writer_id": binding["writer"]["id"],
                      "reason": "Stopped rework and reconciled effects", "stopped": True}
        ended = self.ok(route + "/writer/withdraw", RUNNER, withdrawal)
        self.assertEqual(ended["state"]["pending_output"], "cancelled")
        # Finalization may advance the execution between withdrawal responses.
        closed = self.wait_execution(binding["item_id"], "cancelled")
        self.assertEqual(closed["state"]["status"], "cancelled")
        replay = self.ok(route + "/writer/withdraw", RUNNER, withdrawal)
        self.assertEqual(replay["state"]["status"], "cancelled")
        self.assertIsNone(replay["state"]["pending_output"])
        for response in (ended, replay):
            self.assertEqual(response["writer"]["id"], binding["writer"]["id"])
            self.assertEqual(response["writer"]["state"], "ended")
            self.assertIsNotNone(response["writer"]["ended_at"])
            self.assertFalse(response["writer"]["building"])
            self.assertIsNone(response["writer"]["handoff_head"])
        capacity = self.ok("/v1/dispatch/settings", OWNER)
        self.assertEqual((capacity["building_writers"], capacity["active_writers"]), (1, 1))
        current = self.ok("/v1/writer", other_token)
        self.assertEqual(current["writer"]["id"], other["writer"]["id"])
        self.assertTrue(current["writer"]["building"])
        self.ok("/v1/writer", token, code=401)

    def test_a_rerun_is_delivered_only_by_the_pr_its_writer_published(self):
        binding, token = self.publish("checked_in")
        self.submit(token, binding, pr_url=PR_URL)
        first = self.observe(binding, state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual(first["state"]["status"], "completed")
        rerun = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/rerun", OWNER,
                        {"expected_version": first["version"], "target": "checked_in"})
        second, token, _ = self.register(binding["item_id"], rerun["id"])
        second = self.submit(token, second, candidate=OTHER)
        second = self.submit(token, second, reviewed_candidate=OTHER)
        # The reconciler still finds the earlier execution's merged PR on the shared item branch.
        before = self.observe(second, state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual((before["state"]["stage"], before["state"]["status"], before["state"]["primary_pr"]),
                         ("publication", "running", None))
        result = f"/v1/items/{second['item_id']}/executions/{second['id']}/result"
        self.ok(result, token, {"attempt_id": second["writer"]["attempt_id"], "stage": "publication",
                                "expected_version": before["version"], "outcome": "succeeded",
                                "pr_url": PR_URL}, 409)
        second = self.submit(token, second, pr_url="https://github.com/e/r/pull/8")
        self.observe(second, state="closed", merged=True, merge_commit=MERGE, code=409)
        done = self.observe(second, number=8, state="closed", merged=True, head_sha=OTHER, merge_commit=OTHER)
        self.assertEqual((done["state"]["status"], done["state"]["final_output"]["url"]),
                         ("completed", "https://github.com/e/r/pull/8"))

    def test_registered_nondefault_primary_delivers_rerun_without_reusing_history(self):
        binding, token = self.publish("checked_in", target_branch="main")
        self.submit(token, binding, pr_url=PR_URL)
        first = self.observe(binding, state="closed", merged=True, merge_commit=MERGE)
        rerun = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/rerun", OWNER,
                        {"expected_version": first["version"], "target": "checked_in"})
        second, token, _ = self.register(binding["item_id"], rerun["id"])
        second = self.submit(token, second, candidate=OTHER)
        second = self.submit(token, second, reviewed_candidate=OTHER)
        historical = self.observe(second, state="closed", merged=True, merge_commit=MERGE)
        current_url = "https://github.com/e/r/pull/8"
        second = self.submit(token, second, pr_url=current_url)
        branch = "topic/follow-up"
        self.observe(second, state="closed", merged=True, merge_commit=MERGE, code=409)
        self.observe(second, number=8, head_ref=branch, head_sha=HEAD, code=409)
        done = self.observe(second, number=8, head_ref=branch, head_sha=OTHER,
                            state="closed", merged=True, merge_commit=OTHER)
        self.assertEqual((done["state"]["status"], done["state"]["final_output"]["url"]),
                         ("completed", current_url))
        self.assertEqual(done["state"]["final_output"]["revision"]["head"], OTHER)
        self.assertEqual(historical["state"]["primary_pr"], None)
        self.ok("/v1/writer", token, code=401)
        with connect(self.path, mode="ro") as db:
            original = json.loads(db.execute("SELECT state_json FROM executions WHERE id=?",
                                            (binding["id"],)).fetchone()[0])
            self.assertEqual(original["final_output"], first["state"]["final_output"])
            writer = db.execute("SELECT ended_at,building FROM writers WHERE id=?",
                                (second["writer"]["id"],)).fetchone()
            self.assertIsNotNone(writer["ended_at"])
            self.assertFalse(writer["building"])
            self.assertEqual(db.execute(
                "SELECT count(*) FROM attempts WHERE execution_id=? AND ended_at IS NULL",
                (second["id"],)).fetchone()[0], 0)
            self.assertGreater(db.execute(
                "SELECT count(*) FROM github_observations WHERE execution_id=? AND pr_url=?",
                (second["id"], PR_URL)).fetchone()[0], 0)

    def test_nondefault_primary_requires_registration_and_current_handoff_head(self):
        binding, token = self.publish("checked_in")
        branch = "codex/topic"
        self.observe(binding, head_ref=branch, code=409)
        self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/result", token, {
            "attempt_id": binding["writer"]["attempt_id"], "stage": "publication",
            "expected_version": binding["version"], "outcome": "succeeded",
            "pr_url": "https://github.com/other/repo/pull/7"}, 409)
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.observe(binding, number=8, head_ref=branch, code=409)
        self.observe(binding, head_ref=branch, head_sha=OTHER, code=409)
        self.capacity(token, "building")
        self.capacity(token, "delivering", head=OTHER)
        self.observe(binding, head_ref=branch, state="closed", merged=True, merge_commit=MERGE, code=409)
        done = self.observe(binding, head_ref=branch, head_sha=OTHER, state="closed",
                            merged=True, merge_commit=MERGE)
        self.assertEqual(done["state"]["status"], "completed")

    def test_nondefault_primary_preserves_target_and_merge_evidence_guards(self):
        for fields, code in (
                ({"state": "closed", "merged": True}, 200),
                ({"state": "open", "merged": True, "merge_commit": MERGE}, 200),
                ({"state": "closed", "merged": False, "merge_commit": MERGE}, 200),
                ({"state": "closed", "merged": True, "merge_commit": MERGE, "draft": True}, 409),
                ({"state": "closed", "merged": True, "merge_commit": MERGE, "base_ref": "other"}, 200)):
            with self.subTest(fields=fields):
                binding, token = self.publish("checked_in", target_branch="main")
                self.submit(token, binding, pr_url=PR_URL)
                state = self.observe(binding, head_ref="topic/actual-head", code=code, **fields)["state"]
                self.assertNotEqual(state["status"], "completed")
                self.assertIsNone(state["final_output"])
                self.assertIsNone(self.ok("/v1/writer", token)["writer"]["ended_at"])

    def test_deployment_observations_refresh_flags_without_reopening_delivery(self):
        binding, token = self.publish("checked_in", target_branch="main")
        self.submit(token, binding, pr_url=PR_URL)
        path = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
        pull = {"number": 7, "state": "closed", "merged": True, "draft": False,
                "head_ref": item_branch(binding["item_id"]), "head_sha": HEAD, "base_ref": "main",
                "base_sha": BASE, "merge_commit": MERGE}
        body = {"pr": pull, "target_base": "main",
                "deployment": {"commit": MERGE, "check_name": "deploy", "state": "pending"}}

        def observe(**fields):
            return self.ok(path + "/github-observation", RUNNER,
                           dict(body, observed_at=datetime.now(UTC).isoformat(), **fields))

        # A pending deployment doesn't delay completion or keep a writer alive.
        observe()
        completed = self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"]
        self.assertEqual(completed["state"]["status"], "completed")
        self.ok("/v1/writer", token, code=401)
        for state, kind in (("pending", "deployment_pending"), ("failed", "deployment_failed"),
                            ("deployed", "deployed"), ("pending", "deployment_pending")):
            body["deployment"]["state"] = state
            observe()
            self.assertFalse(observe()["recorded"])
            found = [flag for flag in self.ok("/v1/flags", OWNER)["flags"]
                     if flag["execution_id"] == binding["id"]]
            self.assertEqual([flag["kind"] for flag in found], [kind])
            self.assertIn(MERGE, found[0]["reason"])
            self.assertEqual(self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"], completed)
            page = self.ok("/v1/operator/executions?kind=closed", OWNER)
            self.assertEqual((page["items"][0]["outcome"], page["items"][0]["delivery"]["merge_commit"]),
                             ("checked_in", MERGE))
            self.assertEqual(page["items"][0]["deployment"]["state"], state)
        # A delayed older snapshot cannot restore a previous failed state.
        stale = dict(body, deployment=dict(body["deployment"], state="failed"),
                     observed_at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat())
        self.ok(path + "/github-observation", RUNNER, stale)
        self.assertIn("deployment_pending", {flag["kind"] for flag in self.ok("/v1/flags", OWNER)["flags"]})
        # A closed execution only accepts its own delivered PR, head and merge commit.
        for fields, code in (
            ({"deployment": None}, 409),
            ({"pr": dict(pull, head_sha=OTHER)}, 409),
            ({"pr": dict(pull, number=8)}, 409),
            ({"pr": dict(pull, merge_commit=OTHER),
              "deployment": dict(body["deployment"], commit=OTHER)}, 409),
            ({"pr": dict(pull, merged=False)}, 422),
            ({"pr": dict(pull, base_ref="dev"), "target_base": "dev"}, 409),
        ):
            self.ok(path + "/github-observation", RUNNER,
                    dict(body, observed_at=datetime.now(UTC).isoformat(), **fields), code)
        self.ok("/v1/reconcilers/local/heartbeat", RUNNER, {"deployment_checks": {"repo": None}})
        self.assertFalse([flag for flag in self.ok("/v1/flags", OWNER)["flags"]
                          if flag["execution_id"] == binding["id"]])
        self.assertEqual(self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"], completed)
        self.ok("/v1/reconcilers/local/heartbeat", RUNNER, {"deployment_checks": {"repo": None}})
        self.assertEqual(self.ok("/v1/operator/executions?kind=closed", OWNER)["items"][0]["deployment"]["state"],
                         "disabled")
    def test_a_pr_into_another_base_never_delivers(self):
        binding, token = self.publish("ready_for_check_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        wrong = self.observe(binding, base_ref="dev")
        self.assertEqual((wrong["state"]["status"], wrong["state"]["ready_revision"]), ("waiting_for_external", None))
        self.assertIn("wrong_base", {flag["kind"] for flag in self.ok("/v1/flags", OWNER)["flags"]})
        merged = self.observe(binding, base_ref="dev", state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual((merged["state"]["status"], merged["state"]["final_output"]),
                         ("waiting_for_input", None))
        self.assertIn("merged into a branch other than", merged["state"]["wait"]["reason"])

    def test_ready_head_unblocks_dependents_and_closes_a_ready_target(self):
        binding, token = self.publish("checked_in")
        dependent, dependent_execution = self.pr_item(
            "report", dependencies=[{"upstream_id": binding["item_id"], "milestone": "ready_for_check_in"}])
        waiting, dependent_token, _ = self.register(dependent, dependent_execution)
        self.assertIsNone(waiting["writer"]["attempt_id"])
        self.submit(token, binding, pr_url=PR_URL)
        self.assertEqual(self.observe(binding, draft=True)["state"]["status"], "waiting_for_external")
        self.assertIsNone(self.ok("/v1/writer/attempt", dependent_token, method="POST")["writer"]["attempt_id"])
        self.assertEqual(self.observe(binding)["state"]["status"], "waiting_for_external")
        self.assertEqual(self.ok("/v1/writer/attempt", dependent_token, method="POST")["state"]["status"],
                         "running")

        ready, ready_token = self.publish("ready_for_check_in")
        self.submit(ready_token, ready, pr_url=PR_URL)
        self.assertEqual(self.observe(ready)["state"]["status"], "completed")
        self.ok("/v1/writer", ready_token, code=401)

    def test_closed_pr_asks_the_owner(self):
        binding, token = self.publish("checked_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        closed = self.observe(binding, state="closed")
        self.assertEqual((closed["state"]["status"], closed["state"]["wait"]["trigger"]),
                         ("waiting_for_input", "owner reply"))


    def test_completed_ready_merge_advances_once_and_releases_check_in_dependency(self):
        for head, ancestry in ((HEAD, {}), (OTHER, {"merged_head_ancestor": HEAD})):
            with self.subTest(head=head):
                binding, token = self.publish("ready_for_check_in")
                self.submit(token, binding, pr_url=PR_URL)
                ready = self.observe(binding)
                self.assertEqual(ready["state"]["status"], "completed")
                dependent, execution_id = self.pr_item(
                    "report", dependencies=[{"upstream_id": binding["item_id"], "milestone": "checked_in"}])
                waiting, dependent_token, _ = self.register(dependent, execution_id)
                self.assertIsNone(waiting["writer"]["attempt_id"])
                self.assertIn("verified head or a descendant", waiting["unmet_dependencies"][0]["reason"])
                self.assertIsNone(self.ok("/v1/writer/attempt", dependent_token,
                                          method="POST")["writer"]["attempt_id"])
                merge = dict(state="closed", merged=True, head_sha=head, merge_commit=MERGE,
                             merged_at="2026-11-24T06:33:57Z", merge_method="squash_or_rebase", **ancestry)
                done = self.observe(binding, **merge)
                self.assertEqual((done["state"]["status"], done["version"]),
                                 ("completed", ready["version"] + 1))
                output = done["state"]["final_output"]
                self.assertEqual((output["merge_commit"], output["revision"]["head"]), (MERGE, head))
                self.assertTrue(output["merged_at"].startswith("2026-11-24T06:33:57"))
                self.assertEqual(self.observe(binding, **merge)["version"], done["version"])
                self.ok("/v1/writer", token, code=401)
                eligible = self.ok("/v1/writer/attempt", dependent_token, method="POST")
                self.assertEqual(eligible["state"]["status"], "running")
                with connect(self.path, mode="ro") as db:
                    transitions = db.execute(
                        "SELECT count(*) FROM transition_history WHERE execution_id=? AND event='pr_observed'",
                        (binding["id"],)).fetchone()[0]
                self.assertEqual(transitions, 2)  # Ready completion, then merged enrichment.
                page = self.ok("/v1/operator/executions?kind=closed&outcome=checked_in", OWNER)
                row = next(row for row in page["items"] if row["id"] == binding["id"])
                self.assertEqual(row["delivery"]["merge_commit"], MERGE)

    def test_completed_ready_rejects_other_pr_and_ignores_unverified_merges(self):
        binding, token = self.publish("ready_for_check_in")
        self.submit(token, binding, pr_url=PR_URL)
        ready = self.observe(binding)
        merged = dict(state="closed", merged=True, merge_commit=MERGE, merged_at="2026-11-24T06:33:57Z")
        self.observe(binding, number=8, code=409, **merged)
        for pull in (
                {"state": "closed"},
                dict(merged, head_sha=OTHER),
                dict(merged, head_sha=OTHER, merged_head_ancestor=BASE),
                dict(merged, base_ref="dev"),
                dict(merged, merged_at=None),
                dict(merged, draft=True),
        ):
            with self.subTest(pull=pull):
                unchanged = self.observe(binding, **pull)
                self.assertEqual((unchanged["state"], unchanged["version"]), (ready["state"], ready["version"]))
        draft, token = self.publish("ready_for_check_in", publication_mode="draft")
        self.submit(token, draft, pr_url=PR_URL)
        self.assertEqual(self.observe(draft, draft=True)["state"]["status"], "completed")
        self.observe(draft, code=409, **merged)

    def test_draft_publication_verifies_github_without_releasing_ready_dependencies(self):
        for target in ("ready_for_check_in", "checked_in"):
            with self.subTest(target=target):
                binding, token = self.publish(target, publication_mode="draft", target_branch="main")
                dependent, execution_id = self.pr_item(
                    "report", dependencies=[{"upstream_id": binding["item_id"], "milestone": "ready_for_check_in"}])
                waiting, dependent_token, _ = self.register(dependent, execution_id)
                self.assertIsNone(waiting["writer"]["attempt_id"])
                binding = self.submit(token, binding, pr_url=PR_URL)
                self.assertEqual(binding["state"]["publication_mode"], "draft")
                self.assertIn("open draft", binding["state"]["wait"]["reason"])
                for pull, flag in (({}, "draft_required"), ({"draft": True, "base_ref": "dev"}, "wrong_base")):
                    state = self.observe(binding, **pull)["state"]
                    self.assertEqual(state["status"], "waiting_for_external")
                    self.assertEqual(state["candidate"], HEAD)
                    self.assertIsNone(state["ready_revision"])
                    self.assertIn(flag, {f["kind"] for f in self.ok("/v1/flags", OWNER)["flags"]
                                         if f["item_id"] == binding["item_id"]})
                # Draft-only publication does not wait for ready-only CI or mergeability.
                body = {"observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
                        "pr": {"number": 7, "state": "open", "merged": False, "draft": True,
                               "head_ref": item_branch(binding["item_id"]), "head_sha": HEAD,
                               "base_ref": "main", "base_sha": BASE}}
                route = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
                self.ok(route + "/github-observation", RUNNER, body)
                state = self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"]["state"]
                self.assertEqual((state["status"], state["final_output"]["draft"]), ("completed", True))
                self.assertIsNone(state["ready_revision"])
                self.ok("/v1/writer", token, code=401)
                self.assertIsNone(self.ok("/v1/writer/attempt", dependent_token, method="POST")["writer"]["attempt_id"])
                board = self.ok(f"/v1/operator/executions/{binding['id']}/timeline", OWNER)["item"]
                self.assertEqual((board["publication_mode"], board["outcome"]), ("draft", "draft_published"))
                self.assertIsNone(board["delivery"])

    def test_a_draft_push_after_self_review_is_reviewed_before_delivery(self):
        binding, token = self.publish("ready_for_check_in", publication_mode="draft", target_branch="main")
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.observe(binding)
        # The writer sees its own execution's flags, so a draft_required flag can't stall unseen.
        self.assertIn("draft_required", {flag["kind"] for flag in self.ok("/v1/writer", token)["flags"]})
        state = self.observe(binding, draft=True, head_sha=OTHER)["state"]
        self.assertEqual((state["stage"], state["status"], state["candidate"]), ("self_review", "queued", OTHER))
        self.assertEqual(self.ok("/v1/writer", token)["flags"], [])
        # A replacement writer can pick up the re-review of a draft that is already published.
        binding, token, _ = self.register(binding["item_id"], binding["id"], replaces=binding["writer"]["id"],
                                          replaced_stopped=True)
        binding = self.submit(token, binding, reviewed_candidate=OTHER)
        binding = self.submit(token, binding, pr_url=PR_URL)
        state = self.observe(binding, draft=True, head_sha=OTHER)["state"]
        self.assertEqual((state["status"], state["candidate"], state["final_output"]["draft"]),
                         ("completed", OTHER, True))

    def test_draft_intake_survives_rerun(self):
        item_id, execution_id = self.pr_item("checked_in", publication_mode="draft")
        binding, token, _ = self.register(item_id, execution_id)
        binding = self.submit(token, binding, candidate=HEAD)
        binding = self.submit(token, binding, reviewed_candidate=HEAD)
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.observe(binding, draft=True)
        rerun = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/rerun", OWNER,
                        {"expected_version": self.version(item_id), "target": "checked_in"})
        self.assertEqual(rerun["state"]["publication_mode"], "draft")
        self.ok("/v1/items", OWNER, {"repository_id": "repo", "goal": "No PR", "target": "report",
                                    "publication_mode": "draft"}, 422)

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
            self.assertIsNone(projected["next_action"])
        confirmed = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, {
            "captain_id": self.captain["id"], "writer_id": writer["id"], "session_id": "native"},
            method="PATCH")
        projected = self.ok(f"/v1/operator/items/{item_id}", OWNER)["item"]
        self.assertIsNone(projected["wait_reason"])
        self.assertIn("A worker is running", projected["next_action"])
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

    def test_task_first_inventory_uses_full_nonce_not_duplicate_titles(self):
        first_item, first_execution = self.item()
        second_item, second_execution = self.item()
        first, _, _ = self.register(first_item, first_execution, nonce="abcdef" + "1" * 16)
        second, _, _ = self.register(second_item, second_execution, nonce="abcdef" + "2" * 16)
        name = shift.writer_session_name("Fix recovery")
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
            self.assertIsNone(row["next_action"])
        self.ok(route, RUNNER, dict(action, reason="Charter max_writers=1"), 201)
        self.assertEqual(self.ok(timeline, OWNER)["item"]["wait_reason"], "Charter max_writers=1")
        self.ok(route, RUNNER, dict(action, action="released", reason="Capacity available"), 201)
        self.assertIsNone(self.ok(timeline, OWNER)["item"]["wait_reason"])


if __name__ == "__main__":
    unittest.main()
