from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import unittest
from unittest import mock

from phalanx import shift, workspaces
from phalanx.api_client import APIClient, APIError
from phalanx.charter import load_charter
from phalanx.work_cli import credential, staged_kickoff

from fixtures import OWNER, git
from shift_fixtures import CHARTER, ShiftFixture


class ShiftLaunchTest(ShiftFixture, unittest.TestCase):
    def test_codex_blocker_precedes_reservation_and_other_captains_remain_eligible(self):
        codex = {**self.config, "runtime": "codex"}
        ready = {"app_server": "reachable", "windows_sandbox": "ready", "blocker": None}
        blocked = {**ready, "windows_sandbox": "updateRequired",
                   "blocker": "Codex Windows sandbox reports updateRequired. Repair in Codex, then heartbeat."}
        item = self.item()
        with mock.patch.object(shift.codex_threads, "readiness", return_value=ready) as probe:
            captain = shift.start(self.api, self.charter, "codex-captain", config=codex)["captain"]["id"]
            probe.return_value = blocked
            with self.assertRaisesRegex(ValueError, "updateRequired"):
                shift.launch(self.api, codex, self.charter, captain, item["id"])
            route = f"/v1/operator/items/{item['id']}"
            observed = self.api(route)["item"]
            self.assertIsNone(observed["writer"])
            self.assertIn("updateRequired", observed["pickup"]["reason"])
            self.assertIn("heartbeat", observed["pickup"]["trigger"])

            other = shift.start(self.api, self.charter, "other-captain", config=self.config)["captain"]["id"]
            self.assertEqual(self.api(route)["item"]["pickup"]["captain_ids"], [other])
            summaries = self.api("/v1/captains?view=summary")["captains"]
            self.assertEqual(next(row for row in summaries if row["id"] == captain)["launch_blocker"], blocked["blocker"])

            probe.return_value = ready
            result = shift.launch_fill(self.api, codex, self.charter, captain)
            self.assertEqual(result["runtime_readiness"], ready)
            self.assertEqual(result["reserved_count"], 1)
            self.assertEqual(result["launches"][0]["writer"]["captain_id"], captain)
            self.assertNotIn("launch_blocker", self.api(f"/v1/captains/{captain}")["pickup"])

    def test_launch_uses_server_redacted_name_without_changing_goal(self):
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        goal = 'Fix token="example"ghp_example in logs'
        item = self.item(goal=goal)
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        self.assertEqual(launched["session_name"], "Fix [redacted][redacted] in logs [phx]")
        self.assertIn(goal, launched["kickoff"])

    def test_captain_launches_a_replayable_writer_and_counts_wakes(self):
        started = shift.start(self.api, self.charter, "chat-1", config=self.config)
        captain = started["captain"]["id"]
        self.assertEqual(shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"], captain)
        self.assertEqual(started["captain"]["charter_revision"], self.charter["revision"])
        item = self.item()
        other = self.item("other")

        with mock.patch("phalanx.workspaces.git", wraps=workspaces.git) as calls:
            launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        checkout = Path(self.config["repositories"]["repo"]["checkout"]).resolve()
        checkout_calls = [call.args[1:] for call in calls.call_args_list if call.args[0] == checkout]
        self.assertEqual(sum(args[:2] == ("rev-parse", "--show-toplevel") for args in checkout_calls), 1)
        self.assertEqual(sum(args[:3] == ("config", "--get-all", "remote.origin.url") for args in checkout_calls), 1)
        writer = launched["writer"]
        self.assertEqual((launched["status"], writer["state"], writer["captain_id"]), ("running", "launching", captain))
        self.assertEqual(launched["session_name"], "Write the report [phx]")
        self.assertEqual(launched["session_identity"], {
            "item_id": item["id"], "writer_id": writer["id"], "writer_nonce": writer["nonce"]})
        self.assertLessEqual(len(launched["session_name"]), 40)
        self.assertEqual(launched["session_workspace"], "ws-1")
        worktree = Path(launched["worktree"])
        self.assertTrue(worktree.is_relative_to(Path(self.config["worktrees"]).resolve()))
        for text in (str(worktree), writer["nonce"], "Write the report", "- Cite files", "python -m phalanx work"):
            self.assertIn(text, launched["kickoff"])
        base_url, token = credential(worktree)
        self.assertEqual(APIClient(base_url, token).call("/v1/writer")["writer"]["id"], writer["id"])

        replay = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        self.assertEqual((replay["writer"]["id"], replay["writer"]["nonce"]), (writer["id"], writer["nonce"]))
        self.assertEqual(replay["session_name"], launched["session_name"])
        self.assertNotIn(token, launched["session_name"])
        self.assertNotIn(token, json.dumps(launched["session_identity"]))
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        self.api(route + "/withdraw", body={"captain_id": captain, "writer_id": writer["id"],
                                            "reason": "never launched"})
        fresh = shift.launch(self.api, self.config, self.charter, captain, item["id"])["writer"]
        self.assertNotIn(fresh["nonce"], (writer["nonce"],))
        self.assertEqual(fresh["state"], "launching")
        self.api(route, body={"captain_id": captain, "writer_id": fresh["id"], "session_id": "s-1"}, method="PATCH")

        status = shift.status(self.api, self.charter)
        by_id = {entry["item_id"]: entry for entry in status["items"]}
        self.assertEqual(by_id[item["id"]]["writer"]["session_id"], "s-1")
        self.assertEqual(by_id[other["id"]]["pickup"]["code"], "repository_blocked")

        beat = shift.heartbeat(self.api, self.charter, captain, wake=True, focus=[item["id"]],
                               sessions=[{"id": "s-1", "name": launched["session_name"]}])
        self.assertEqual((beat["captain"]["wake_count"], beat["shift"]["handoff_due"]), (1, []))
        first_seen = beat["captain"]["sessions"][0]["first_seen"]
        beat = shift.heartbeat(self.api, self.charter, captain, wake=True, handoff_note="Pilot running")
        self.assertEqual((beat["captain"]["wake_count"], beat["captain"]["focus"], beat["captain"]["sessions"]),
                         (2, [item["id"]], [{"id": "s-1", "name": launched["session_name"], "first_seen": first_seen}]))
        self.assertEqual(beat["shift"]["handoff_due"], [])
        ended = shift.heartbeat(self.api, self.charter, captain, state="ended")["captain"]
        self.assertEqual((ended["state"], ended["handoff_note"], ended["wake_count"]), ("ended", "Pilot running", 2))

    def test_launch_prompt_hands_off_the_exact_staged_kickoff_by_digest_and_nonce(self):
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item(goal="Résumé the report ✓")
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        worktree, nonce = Path(launched["worktree"]), launched["session_identity"]["writer_nonce"]
        digest = hashlib.sha256(launched["kickoff"].encode("utf-8")).hexdigest()
        self.assertEqual(launched["kickoff_sha256"], digest)
        prompt = launched["launch_prompt"]
        for text in (nonce, item["id"], str(worktree), f"python -m phalanx work kickoff --sha256 {digest}"):
            self.assertIn(text, prompt)
        self.assertLess(len(prompt) * 10, len(launched["kickoff"]))
        printed = subprocess.run([sys.executable, "-m", "phalanx", "work", "kickoff", "--sha256", digest],
                                 cwd=worktree, capture_output=True, check=True,
                                 env={**os.environ, "PYTHONPATH": str(Path(shift.__file__).parents[1])})
        self.assertEqual(printed.stdout, launched["kickoff"].encode("utf-8"))

        replay = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        self.assertEqual((replay["kickoff_sha256"], replay["launch_prompt"]), (digest, prompt))

        staged = Path(git(worktree, "rev-parse", "--absolute-git-dir")) / "phalanx-writer-kickoff.md"
        staged.write_bytes(launched["kickoff"].replace(nonce, "other-nonce").encode("utf-8"))
        with self.assertRaisesRegex(ValueError, "does not match"):
            staged_kickoff(digest, worktree)
        forged = hashlib.sha256(staged.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, "writer nonce"):
            staged_kickoff(forged, worktree)

        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        self.api(route + "/withdraw", body={"captain_id": captain, "writer_id": launched["writer"]["id"],
                                            "reason": "never launched"})
        fresh = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        self.assertNotEqual(fresh["session_identity"]["writer_nonce"], nonce)
        self.assertIn(fresh["session_identity"]["writer_nonce"], fresh["launch_prompt"])
        with self.assertRaisesRegex(ValueError, "does not match"):
            staged_kickoff(digest, worktree)
        self.assertEqual(staged_kickoff(fresh["kickoff_sha256"], worktree), fresh["kickoff"])

    def test_launch_projects_current_review_requirement_without_captain_notes_or_permissions(self):
        path = Path(self.config["charter"])
        path.write_text(CHARTER + 'notes = "Historical routing: old reviewer only. Captain may deploy services."\n',
                        encoding="utf-8")
        current = load_charter(self.config)
        captain = shift.start(self.api, current, "review-captain", config=self.config)["captain"]["id"]
        item = self.item(target="checked_in")
        launched = shift.launch(self.api, self.config, current, captain, item["id"],
                                independent_final_head_review=True, charter_revision=current["revision"])
        expected = {"charter_revision": current["revision"], "repository": "repo",
                    "independent_final_head_review": "required"}
        self.assertEqual(launched["writer_authority"], expected)
        projected = launched["kickoff"].split("## Current writer review authority\n\n", 1)[1].split(
            "\n\n", 1)[0]
        self.assertEqual(json.loads(projected), expected)
        status, timeline = self.request(f"/v1/items/{item['id']}/executions/{launched['execution_id']}/timeline", OWNER)
        self.assertEqual(status, 200, timeline)
        projected = next(event["details"] for event in timeline if event["event"] == "independent_review_required")
        self.assertEqual(projected["charter_revision"], current["revision"])
        self.assertNotIn(current["notes"], launched["kickoff"])
        self.assertNotIn(current["allowed_actions"][0], projected)
        path.write_text(CHARTER + 'notes = "Current requirement: independent final-head approval."\n',
                        encoding="utf-8")
        changed = load_charter(self.config)
        with self.assertRaises(shift.ShiftError):
            shift.launch(self.api, self.config, changed, captain, item["id"],
                         independent_final_head_review=True, charter_revision=current["revision"])
        replay = shift.launch(self.api, self.config, changed, captain, item["id"],
                              independent_final_head_review=True, charter_revision=changed["revision"])
        self.assertEqual(replay["writer"]["id"], launched["writer"]["id"])
        self.assertEqual(replay["writer"]["nonce"], launched["writer"]["nonce"])
        self.assertEqual(replay["writer_authority"]["charter_revision"], changed["revision"])
        omitted = shift.launch(self.api, self.config, changed, captain, item["id"])
        self.assertEqual(omitted["writer_authority"]["independent_final_head_review"], "unspecified")
        self.assertIn("adds no review wait", " ".join(omitted["kickoff"].split()))

    def test_fill_skips_preparation_failure_and_reserves_to_deficit(self):
        self.request("/v1/dispatch/settings", OWNER, {"max_writers": 2, "max_building_writers": 2}, method="PUT")
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        blocked = self.item(priority="urgent")
        malformed, incomplete = self.item(), self.item()
        next_items = [self.item(priority="low") for _ in range(3)]
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        manager = workspaces.WorkspaceManager(checkout, self.source.as_uri(), Path(self.config["worktrees"]))
        incomplete_intent = json.dumps({
            "item_id": incomplete["id"], "execution_id": incomplete["execution"]["id"],
            "captain_id": captain, "nonce": "incomplete-intent", "replaces": None,
        })
        staged = {}
        for item, content in ((malformed, '{"invalid'), (incomplete, incomplete_intent)):
            workspace = manager.prepare_from_origin(item["id"], branch="main")
            pending = shift.credential_path(workspace.path).with_name(shift.PENDING)
            pending.write_text(content, encoding="utf-8")
            staged[pending] = content
        candidates = shift.status(self.api, self.charter, captain)["pickup_candidates"]
        self.assertEqual(candidates[0], blocked["id"])
        self.assertCountEqual(candidates[1:3], [malformed["id"], incomplete["id"]])
        self.assertCountEqual(candidates[3:], [item["id"] for item in next_items])

        with mock.patch.object(shift, "_prepare_npm", side_effect=[
                shift.ShiftError("npm lockfile is invalid"), None, None]) as prepare:
            result = shift.launch_fill(self.api, self.config, self.charter, captain)

        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(result["reserved_count"], 2)
        self.assertEqual([row["item_id"] for row in result["launches"]], candidates[3:5])
        self.assertCountEqual([(error["item_id"], error["reason"]) for error in result["errors"]], [
            (blocked["id"], "Not reserved: npm lockfile is invalid"),
            (malformed["id"], f"Not reserved: Malformed writer credential: {shift.PENDING}"),
            (incomplete["id"], f"Not reserved: Malformed writer credential: {shift.PENDING}"),
        ])
        self.assertEqual(prepare.call_count, 3)
        for item_id in candidates[:3]:
            self.assertIsNone(self.api(f"/v1/operator/items/{item_id}")["item"]["writer"])
        for pending, content in staged.items():
            self.assertEqual(pending.read_text(encoding="utf-8"), content)

    def test_fill_stops_on_lost_registration_reply_and_replays_only_that_item(self):
        self.request("/v1/dispatch/settings", OWNER, {"max_writers": 3, "max_building_writers": 3}, method="PUT")
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        coordinator = shift.start(self.api, self.charter, "read-only",
                                  config={**self.config, "workspace_read_only": True})["captain"]["id"]
        first, item, later = self.item(priority="urgent"), self.item(), self.item(priority="low")
        # A normal-config heartbeat cannot convert the coordinator into the writable peer.
        beat = shift.heartbeat(self.api, self.charter, coordinator, config=self.config)
        self.assertTrue(beat["captain"]["pickup"]["workspace_read_only"])
        status = shift.status(self.api, self.charter, coordinator)
        self.assertEqual(status["launch_deficit"], 0)
        self.assertTrue(all(row["pickup"]["captain_ids"] == [captain] for row in status["items"]))
        with self.assertRaisesRegex(ValueError, "read-only workspace"):
            shift.launch(self.api, self.config, self.charter, coordinator, item["id"])
        self.assertFalse(Path(self.config["worktrees"]).exists())
        committed = []

        def lose_reply(route, **options):
            if route == "/v1/issue-scout":
                raise APIError("Scout status unavailable", 503)
            response = self.api(route, **options)
            if route.startswith(f"/v1/items/{item['id']}/") and route.endswith("/writer") and "body" in options:
                committed.append(response)
                raise ConnectionError("Registration committed, reply lost")
            return response

        result = shift.launch_fill(lose_reply, self.config, self.charter, captain)
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual([row["item_id"] for row in result["launches"]], [first["id"]])
        error, = result["errors"]
        self.assertEqual(error["item_id"], item["id"])
        self.assertIn("reply lost", error["reason"])
        self.assertIn("Reconcile this item", error["recovery"])
        self.assertIsNone(self.api(f"/v1/operator/items/{later['id']}")["item"]["writer"])
        self.assertEqual(shift.launch(self.api, self.config, self.charter, captain, later["id"])["status"], "running")

        original = committed[0]["writer"]
        self.assertEqual(original["captain_id"], captain)
        pending = self.api(f"/v1/operator/items/{item['id']}")["item"]
        self.assertEqual(pending["writer"]["state"], "launching")
        self.assertEqual(pending["writer"]["nonce"], original["nonce"])
        self.assertIn("handoff pending", pending["wait_reason"])
        self.assertIn("fresh full native inventory", pending["resume_trigger"])
        self.assertEqual((pending["writer"]["created_at"], pending["writer"]["confirmed_at"]),
                         (original["created_at"], None))
        replay = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        self.assertEqual(replay["writer"], original)
        worktree = Path(replay["worktree"])
        self.assertFalse(shift.credential_path(worktree).with_name(shift.PENDING).exists())
        base_url, token = credential(worktree)
        self.assertEqual(APIClient(base_url, token).call("/v1/writer")["writer"], original)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM writers").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 3)

    def test_read_only_transition_recovers_lost_receipt_without_writes(self):
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item()
        committed = []

        def lose_reply(route, **options):
            response = self.api(route, **options)
            if route.endswith("/writer") and "body" in options:
                committed.append(response["writer"])
                raise ConnectionError("Registration committed, reply lost")
            return response

        with self.assertRaisesRegex(ConnectionError, "reply lost"):
            shift.launch(lose_reply, self.config, self.charter, captain, item["id"])
        shift.heartbeat(self.api, self.charter, captain, config={**self.config, "workspace_read_only": True})

        def read_only(route, **options):
            self.assertNotIn("body", options)
            return self.api(route, **options)

        with (mock.patch.object(shift.WorkspaceManager, "prepare_from_origin") as prepare,
              mock.patch.object(shift, "wait_file_lock") as lock):
            receipt = shift.launch(read_only, self.config, self.charter, captain, item["id"])
        prepare.assert_not_called()
        lock.assert_not_called()
        for field in ("id", "nonce", "captain_id", "state"):
            self.assertEqual(receipt["writer"][field], committed[0][field])
        self.assertEqual(receipt["outcome"], "receipt_only")
        self.assertNotIn("launch_prompt", receipt)
        with self.assertRaisesRegex(ValueError, "No local intent matches"):
            shift.launch(read_only, self.config, self.charter, captain, item["id"], replaces="not-the-intent")

    def test_native_creation_before_confirmation_recovers_the_same_full_nonce_at_capacity(self):
        self.request("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item()
        held = self.item()
        reason = f"Owner requires ordered delivery behind {item['id']}"
        self.api(f"/v1/items/{held['id']}/captain-actions",
                 body={"captain_id": captain, "action": "held", "reason": reason})
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        original = launched["writer"]
        # Native creation succeeded but the Captain was interrupted before confirmation.
        shift.heartbeat(self.api, self.charter, captain, sessions=[
            {"id": "unrelated", "name": launched["session_name"], "writer_nonce": "other_nonce_123456"},
            {"id": "created", "name": "Renamed task", "writer_nonce": original["nonce"]},
        ])
        # Resume with a fresh CLI process and the existing API after an interrupted native create.
        resumed = self.shift_cli("status", "--captain", captain)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        view = json.loads(resumed.stdout)
        rows = {row["item_id"]: row for row in view["items"]}
        pending = rows[item["id"]]
        self.assertEqual(pending["execution_id"], launched["execution_id"])
        self.assertEqual(pending["writer"]["id"], original["id"])
        self.assertIsNone(pending["writer"]["session_id"])
        self.assertIn("fresh full native inventory", pending["resume_trigger"])
        self.assertEqual(rows[held["id"]]["pickup"]["code"], "held")
        self.assertIn(reason, rows[held["id"]]["wait_reason"])
        self.assertEqual(view["captain"]["charter_revision"], self.charter["revision"])
        self.assertIsNone(view["captain"]["compaction_count"])
        self.assertEqual(view["captain"]["successors"], [])
        self.request("/v1/dispatch/settings", OWNER, {"paused": True}, method="PUT")
        replay = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        self.assertEqual(replay["writer"], original)
        inventory = view["captain"]["sessions"]
        (native,) = [session for session in inventory if session["writer_nonce"] == original["nonce"]]
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        body = {"captain_id": captain, "writer_id": original["id"], "session_id": native["id"]}

        def lose_confirmation_reply():
            self.api(route, body=body, method="PATCH")
            raise ConnectionError("Confirmation committed, reply lost")

        with self.assertRaisesRegex(ConnectionError, "reply lost"):
            lose_confirmation_reply()
        recovered = self.api(route, body=body, method="PATCH")["writer"]
        self.assertEqual((recovered["id"], recovered["nonce"], recovered["attempt_id"]),
                         (original["id"], original["nonce"], original["attempt_id"]))
        self.assertEqual(recovered["session_id"], "created")
        self.assertIsNotNone(recovered["confirmed_at"])
        with self.assertRaisesRegex(ValueError, "already confirmed"):
            self.api(route, body=dict(body, session_id="unrelated"), method="PATCH")
        status = shift.status(self.api, self.charter)
        self.assertEqual((status["active_writers"], status["building_writers"]), (1, 1))
        self.assertIsNone(next(row for row in status["items"] if row["item_id"] == item["id"])["wait_reason"])
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM captains").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM writers").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 1)

    def test_writer_cap_counts_intents_and_confirmed_writers_across_captains(self):
        self.request("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        other = shift.start(self.api, self.charter, "chat-2", config=self.config)["captain"]["id"]
        item, queued = self.item(), self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        writer = launched["writer"]
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        flags = self.api("/v1/flags")["flags"]
        for session in (None, "s-1"):
            with self.subTest(session=session):
                if session:
                    self.api(route, body={"captain_id": captain, "writer_id": writer["id"],
                                          "session_id": session}, method="PATCH")
                with self.assertRaisesRegex(ValueError, "Total capacity exhausted: max_writers=1"):
                    shift.launch(self.api, self.config, self.charter, other, queued["id"])
                status = shift.status(self.api, self.charter, other)
                self.assertEqual((status["active_writers"], status["max_writers"]), (1, 1))
                replay = shift.launch(self.api, self.config, self.charter, captain, item["id"])
                self.assertEqual(replay["writer"]["id"], writer["id"])
        self.assertEqual(self.api("/v1/flags")["flags"], flags)
        self.api(route + "/withdraw", body={"captain_id": captain, "writer_id": writer["id"],
                                            "reason": "stopped", "stopped": True})
        self.assertEqual(shift.status(self.api, self.charter)["active_writers"], 0)
        shift.launch(self.api, self.config, self.charter, other, queued["id"])

    def test_replacement_at_writer_cap_releases_only_the_replaced_writer(self):
        self.request("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        replacement = shift.launch(self.api, self.config, self.charter, captain, item["id"],
                                   replaces=launched["writer"]["id"])
        self.assertEqual(replacement["writer"]["replaced_id"], launched["writer"]["id"])
        self.assertEqual(shift.status(self.api, self.charter)["active_writers"], 1)
        replay = shift.launch(self.api, self.config, self.charter, captain, item["id"],
                              replaces=launched["writer"]["id"])
        self.assertEqual(replay["writer"]["id"], replacement["writer"]["id"])
        with self.assertRaisesRegex(ValueError, "max_writers=1"):
            shift.launch(self.api, self.config, self.charter, captain, self.item()["id"])

    def test_unmapped_replacement_preserves_writer_and_capacity(self):
        self.request("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        self.api(route, body={"captain_id": captain, "writer_id": launched["writer"]["id"],
                              "session_id": "original-session"}, method="PATCH")
        worktree = Path(launched["worktree"])
        path = shift.credential_path(worktree)
        saved = path.read_bytes()
        base_url, token = credential(worktree)
        binding = APIClient(base_url, token).call("/v1/writer")
        status = shift.status(self.api, self.charter)
        with closing(sqlite3.connect(self.database)) as db:
            writers = db.execute("SELECT * FROM writers").fetchall()
            attempts = db.execute("SELECT * FROM attempts").fetchall()

        config = {**self.config, "repositories": {}}
        with (mock.patch.object(shift, "WorkspaceManager") as manager,
              self.assertRaisesRegex(shift.ShiftError, "Repository repo has no checkout mapping")):
            shift.launch(self.api, config, self.charter, captain, item["id"],
                         replaces=launched["writer"]["id"])
        manager.assert_not_called()
        self.assertEqual(APIClient(base_url, token).call("/v1/writer"), binding)
        after = shift.status(self.api, self.charter)
        for field in ("active_writers", "building_writers"):
            self.assertEqual(after[field], status[field])
            self.assertEqual(after[field], 1)
        self.assertEqual(path.read_bytes(), saved)
        self.assertFalse(path.with_name(shift.PENDING).exists())
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT * FROM writers").fetchall(), writers)
            self.assertEqual(db.execute("SELECT * FROM attempts").fetchall(), attempts)

    def test_completed_writer_releases_a_place(self):
        self.request("/v1/dispatch/settings", OWNER, {"max_writers": 1, "max_building_writers": 1}, method="PUT")
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        launched = shift.launch(self.api, self.config, self.charter, captain, self.item()["id"])
        base_url, token = credential(Path(launched["worktree"]))
        binding = APIClient(base_url, token).call("/v1/writer")
        for evidence in ({"report_markdown": "# Report\n"},
                         {"report_revision": hashlib.sha256(b"# Report\n").hexdigest()},
                         {"report_revision": hashlib.sha256(b"# Report\n").hexdigest()}):
            binding = APIClient(base_url, token).call(
                              f"/v1/items/{binding['item_id']}/executions/{binding['id']}/result",
                              body={"attempt_id": binding["writer"]["attempt_id"],
                                    "stage": binding["state"]["stage"], "expected_version": binding["version"],
                                    "outcome": "succeeded", **evidence})
        self.assertEqual(binding["state"]["status"], "completed")
        self.assertEqual(shift.status(self.api, self.charter)["active_writers"], 0)
        shift.launch(self.api, self.config, self.charter, captain, self.item()["id"])

    def test_launch_provisions_a_lockfile_before_registration_and_retries_failure(self):
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item()
        mapping = self.config["repositories"]["repo"]
        checkout = Path(mapping["checkout"])
        remote = git(checkout, "config", "--get", "remote.origin.url")
        manager = workspaces.WorkspaceManager(checkout, remote, Path(self.config["worktrees"]))
        workspace = manager.prepare_from_origin(item["id"], branch="main")
        (workspace.path / "package-lock.json").write_text('{"lockfileVersion":3}\n', encoding="utf-8")
        git(workspace.path, "add", "package-lock.json")
        git(workspace.path, "commit", "-m", "Add npm lockfile")

        def install(argv, *, cwd, env, **kwargs):
            self.assertEqual(cwd, workspace.path)
            self.assertEqual(argv[:3], ["npm-test", "ci", "--ignore-scripts"])
            self.assertIn("--include=dev", argv)
            self.assertIn("--dry-run=false", argv)
            self.assertIn("--package-lock-only=false", argv)
            self.assertNotIn("PHALANX_RUNNER_TOKEN", env)
            self.assertFalse(shift.credential_path(cwd).exists())
            return mock.Mock(returncode=1, stderr=b"npm error code E401\nprivate registry detail")

        with mock.patch("phalanx.prepared_checks._npm_command", return_value=["npm-test"]), \
             mock.patch("phalanx.prepared_checks.subprocess.run") as npm, \
             mock.patch.dict("os.environ", {"PHALANX_RUNNER_TOKEN": "not-for-npm"}):
            mapping["checks_environment"] = "operator-prepared wrapper"
            shift._prepare_npm(workspace.path, mapping)
            npm.assert_not_called()
            mapping["npm_dependencies"] = "local"

            npm.side_effect = install
            with self.assertRaisesRegex(shift.ShiftError, r"Cannot prepare workspace.*npm ci.*E401"):
                shift.launch(self.api, self.config, self.charter, captain, item["id"])
            self.assertEqual(shift.status(self.api, self.charter)["active_writers"], 0)

            npm.side_effect = None
            npm.return_value = mock.Mock(returncode=0)
            launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
            replayed = shift.launch(self.api, self.config, self.charter, captain, item["id"])
            self.assertEqual(launched["writer"]["id"], replayed["writer"]["id"])
            self.assertEqual(npm.call_count, 2)

    def test_launch_without_node_lockfile_does_not_look_up_npm(self):
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item()
        with mock.patch("phalanx.prepared_checks._npm_command") as command:
            shift.launch(self.api, self.config, self.charter, captain, item["id"])
            command.assert_not_called()

    def test_launch_kickoff_names_the_repository_checks_environment_or_its_absence(self):
        captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item()
        mapping = self.config["repositories"]["repo"]
        for environment in (None, r'& "C:\checks env\Scripts\python.exe"', "uv run --no-sync python"):
            with self.subTest(environment=environment):
                if environment is not None:
                    mapping["checks_environment"] = environment
                prompt = shift.launch(self.api, self.config, self.charter, captain, item["id"])["kickoff"]
                expected = (f"`{environment}`" if environment is not None
                            else "Not configured. Do not guess an interpreter or command prefix.")
                self.assertIn(f"Checks environment (interpreter or command prefix): {expected}", prompt)
                self.assertIn("python -m phalanx work question", prompt)
                normalized = " ".join(prompt.split())
                self.assertIn("Append check arguments to that environment, not to Phalanx.", normalized)
                self.assertIn("Don't borrow environments or install packages "
                              "(`npm ci`/`npm install` included), even via the shim.", normalized)

    def test_refused_launch_leaves_the_live_credential_untouched(self):
        first = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        second = shift.start(self.api, self.charter, "chat-2", config=self.config)["captain"]["id"]
        item = self.item()
        launched = shift.launch(self.api, self.config, self.charter, first, item["id"])
        worktree = Path(launched["worktree"])
        live = shift.credential_path(worktree)
        before = live.read_bytes()
        for captain, replaces in ((second, None), (first, "0" * 32)):
            with self.subTest(captain=captain), self.assertRaisesRegex(ValueError, "HTTP 409"):
                shift.launch(self.api, self.config, self.charter, captain, item["id"], replaces=replaces)
            self.assertEqual(live.read_bytes(), before)
        base_url, token = credential(worktree)
        self.assertEqual(APIClient(base_url, token).call("/v1/writer")["writer"]["id"], launched["writer"]["id"])
        replay = shift.launch(self.api, self.config, self.charter, first, item["id"])
        self.assertEqual(replay["writer"]["id"], launched["writer"]["id"])
        self.assertEqual(live.read_bytes(), before)

    def test_concurrent_captain_launch_cannot_displace_the_registered_credential(self):
        first = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        second = shift.start(self.api, self.charter, "chat-2", config=self.config)["captain"]["id"]
        item = self.item()
        outcome = {}

        def rival():
            try:
                shift.launch(self.api, self.config, self.charter, second, item["id"])
            except ValueError as error:
                outcome["error"] = str(error)

        thread = None

        def first_api(path, **options):
            nonlocal thread
            result = self.api(path, **options)
            if path.endswith("/writer") and thread is None:
                # The rival launches after the first registration but before its promotion.
                thread = threading.Thread(target=rival)
                thread.start()
                thread.join(2)
            return result

        launched = shift.launch(first_api, self.config, self.charter, first, item["id"])
        thread.join(60)
        self.assertFalse(thread.is_alive())
        self.assertIn("HTTP 409", outcome.get("error", ""))
        base_url, token = credential(Path(launched["worktree"]))
        self.assertEqual(APIClient(base_url, token).call("/v1/writer")["writer"]["id"], launched["writer"]["id"])

    def test_refused_rival_launch_preserves_a_lost_reply_replay(self):
        first = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        second = shift.start(self.api, self.charter, "chat-2", config=self.config)["captain"]["id"]
        item = self.item()

        def lost_reply(path, **options):
            result = self.api(path, **options)
            if path.endswith("/writer"):
                raise APIError("Phalanx API unavailable")
            return result

        with self.assertRaisesRegex(ValueError, "unavailable"):
            shift.launch(lost_reply, self.config, self.charter, first, item["id"])
        with self.assertRaisesRegex(ValueError, "HTTP 409"):
            shift.launch(self.api, self.config, self.charter, second, item["id"])
        replay = shift.launch(self.api, self.config, self.charter, first, item["id"])
        base_url, token = credential(Path(replay["worktree"]))
        self.assertEqual(APIClient(base_url, token).call("/v1/writer")["writer"]["id"], replay["writer"]["id"])
