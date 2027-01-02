"""Owner handoffs: who may ask, what moves, and why one item never gets two active writers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
import io
import json
from pathlib import Path
import sqlite3
from threading import Barrier
import unittest
from unittest import mock

from phalanx import shift
from phalanx.api_client import APIClient
from phalanx.work_cli import credential

from fixtures import OWNER, RUNNER, git, run_cli
from shift_fixtures import ShiftFixture


class Terminal(io.StringIO):
    def isatty(self):
        return True


class HandoffTest(ShiftFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.source = self.captain("source-session")
        self.destination = self.captain("destination-session")
        for captain in (self.source, self.destination):
            shift.heartbeat(self.api, self.charter, captain, config=self.config)
        self.keys = 0

    def captain(self, reference, **config):
        started = shift.start(self.api, self.charter, reference, config={**self.config, **config})
        return started["captain"]["id"]

    def submit(self, token, binding, **fields):
        status, response = self.request(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/result", token, {
            "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
            "expected_version": binding["version"], **fields})
        self.assertEqual(status, 200, response)
        return response

    def handoff(self, *items, to=None, source=None, token=OWNER, key=None, headers=None, **fields):
        self.keys += 1
        body = {"destination_captain_id": to or self.destination, **fields}
        if items:
            body["item_ids"] = list(items)
        if source:
            body["source_captain_id"] = source
        return self.request("/v1/handoffs", token, body, headers, key=key or f"handoff-{self.keys}")

    def handed(self, *items, **options):
        status, receipt = self.handoff(*items, **options)
        self.assertEqual(status, 200, receipt)
        return receipt

    def launched(self, *, session="old-session", **options):
        """An item whose source writer is confirmed in a real worktree."""
        item = self.item(**options)
        launch = shift.launch(self.api, self.config, self.charter, self.source, item["id"])
        self.route = f"/v1/items/{item['id']}/executions/{launch['execution_id']}/writer"
        self.update(launch["writer"]["id"], self.source, session_id=session)
        return launch

    def update(self, writer, captain, **fields):
        status, binding = self.request(self.route, RUNNER, {"captain_id": captain, "writer_id": writer, **fields},
                                       method="PATCH")
        self.assertEqual(status, 200, binding)
        return binding

    def replace(self, launch, captain=None, config=None):
        return shift.launch(self.api, config or self.config, self.charter, captain or self.destination,
                            launch["item_id"], replaces=launch["writer"]["id"])

    def observed(self, item_id):
        return self.api(f"/v1/operator/items/{item_id}")["item"]

    def expire(self, captain):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE captains SET heartbeat_at=? WHERE id=?",
                       ((datetime.now(UTC) - timedelta(days=1)).isoformat(), captain))

    def heartbeat(self, captain, state="active"):
        return self.request(f"/v1/captains/{captain}", RUNNER, {
            "charter_revision": self.charter["revision"], "wake_count": 1, "state": state}, method="PUT")

    def open_writers(self, item_id):
        with closing(sqlite3.connect(self.database)) as db:
            return [row[0] for row in db.execute(
                "SELECT w.id FROM writers w JOIN executions e ON e.id=w.execution_id "
                "WHERE e.item_id=? AND w.ended_at IS NULL", (item_id,))]

    def test_live_source_hands_over_a_retained_writer_with_its_question(self):
        launch = self.launched()
        base_url, token = credential(Path(launch["worktree"]))
        binding = APIClient(base_url, token).call("/v1/writer")
        before = self.submit(token, binding, outcome="needs_input",
                             question={"prompt": "Which scope?", "handoff": "Draft in the worktree"})

        receipt = self.handed(launch["item_id"], reason="Out of quota")
        self.assertEqual((receipt["actor"], receipt["source_captain_id"], receipt["reason"]),
                         ("owner", None, "Out of quota"))
        self.assertEqual([(row["item_id"], row["source_captain_id"], row["writer"]["id"], row["limits"])
                          for row in receipt["items"]],
                         [(launch["item_id"], self.source, launch["writer"]["id"], [])])

        # The same writer, credential, attempt and question continue under the new Captain.
        after = APIClient(base_url, token).call("/v1/writer")
        self.assertEqual(after["state"], before["state"])
        self.assertEqual(after["version"], before["version"])
        self.assertEqual((after["writer"]["id"], after["writer"]["captain_id"]),
                         (launch["writer"]["id"], self.destination))
        self.assertEqual(self.open_writers(launch["item_id"]), [launch["writer"]["id"]])

        # The receiving Captain verifies the owner's decision from the server.
        view = self.observed(launch["item_id"])["handoff"]
        self.assertEqual((view["id"], view["authenticated_by"], view["destination_captain_id"]),
                         (receipt["id"], "owner token", self.destination))
        self.assertEqual(shift.status(self.api, self.charter, self.destination)["owner_handoffs"], [launch["item_id"]])
        self.assertEqual(shift.status(self.api, self.charter, self.source)["owner_handoffs"], [])
        timeline = self.api(f"/v1/items/{launch['item_id']}/executions/{launch['execution_id']}/timeline")
        self.assertIn("owner_handoff", json.dumps(timeline))

        # One item moved, so the source's registration stays live and answers still reach the writer.
        self.assertEqual(self.heartbeat(self.source)[0], 200)
        answer = self.request(f"/v1/items/{launch['item_id']}/executions/{launch['execution_id']}/reply", OWNER,
                              {"expected_version": before["version"], "answer": "All of it"}, key="answer")
        self.assertEqual(answer[0], 200, answer[1])
        self.assertEqual(APIClient(base_url, token).call("/v1/writer/attempt", method="POST")["last_reply"]["answer"],
                         "All of it")

    def test_inherited_writer_is_replaced_only_after_its_stop_is_recorded(self):
        launch = self.launched()
        worktree, writer = Path(launch["worktree"]), launch["writer"]["id"]
        (worktree / "draft.md").write_text("uncommitted\n", encoding="utf-8")
        branch = git(worktree, "branch", "--show-current")
        base_url, old_token = credential(worktree)
        self.handed(launch["item_id"])

        with self.assertRaisesRegex(ValueError, "handed over while busy"):
            self.replace(launch)
        withdrawal = {"captain_id": self.destination, "writer_id": writer, "reason": "replace", "stopped": True}
        status, refusal = self.request(self.route + "/withdraw", RUNNER, withdrawal)
        self.assertEqual(status, 409, refusal)
        self.assertEqual(self.open_writers(launch["item_id"]), [writer])
        self.assertEqual(credential(worktree)[1], old_token)

        # The source launched that session, so it can report the stop without regaining the item.
        stopped = self.update(writer, self.source, state="stopped")
        self.assertEqual(stopped["writer"]["captain_id"], self.destination)
        replacement = self.replace(launch)
        self.assertEqual((replacement["writer"]["replaced_id"], replacement["writer"]["captain_id"]),
                         (writer, self.destination))
        self.assertEqual(self.open_writers(launch["item_id"]), [replacement["writer"]["id"]])
        self.assertEqual(self.request("/v1/writer", old_token)[0], 401)
        self.assertEqual(Path(replacement["worktree"]), worktree)
        self.assertEqual(git(worktree, "branch", "--show-current"), branch)
        self.assertEqual((worktree / "draft.md").read_text(encoding="utf-8"), "uncommitted\n")

        # The rule covers only the inherited writer; the new Captain manages its own as usual.
        self.assertEqual(self.replace(replacement)["writer"]["replaced_id"], replacement["writer"]["id"])

    def test_source_and_other_captains_stay_off_handed_over_work_until_it_lapses(self):
        launch = self.launched()
        item_id, writer = launch["item_id"], launch["writer"]["id"]
        other = self.captain("other-session")
        self.handed(item_id)
        for captain in (self.source, other):
            with self.subTest(captain=captain):
                with self.assertRaisesRegex(ValueError, "only that Captain acts on it while live"):
                    self.replace(launch, captain)
                self.assertEqual(self.request(self.route + "/withdraw", RUNNER, {
                    "captain_id": captain, "writer_id": writer, "reason": "mine", "stopped": True})[0], 409)
                for path, body in (
                        (f"/v1/items/{item_id}/captain-actions", {"action": "note", "reason": "mine"}),
                        (f"/v1/items/{item_id}/executions/{launch['execution_id']}/hold", {
                            "expected_version": launch["version"], "wait": None})):
                    status, refusal = self.request(path, RUNNER, {"captain_id": captain, **body})
                    self.assertEqual(status, 409, refusal)
                    self.assertIn("The owner handed this item", refusal["detail"])
        self.assertEqual(self.request(self.route, RUNNER, {
            "captain_id": other, "writer_id": writer, "state": "stopped"}, method="PATCH")[0], 409)
        self.assertEqual(self.open_writers(item_id), [writer])

        # Recovery is unchanged once the chosen Captain is gone.
        self.expire(self.destination)
        self.update(writer, other, state="stopped")
        recovered = self.replace(launch, other)
        self.assertEqual(recovered["writer"]["captain_id"], other)
        # A late return of the chosen Captain doesn't lock the recovering one out of its own launch.
        self.assertEqual(self.heartbeat(self.destination)[0], 200)
        self.update(recovered["writer"]["id"], other, session_id="recovered-session")

    def test_queued_work_is_offered_only_to_the_chosen_live_captain(self):
        item = self.item()
        self.assertCountEqual(self.observed(item["id"])["pickup"]["captain_ids"], [self.source, self.destination])
        receipt = self.handed(item["id"])
        self.assertEqual((receipt["items"][0]["writer"], receipt["items"][0]["source_captain_id"]), (None, None))
        self.assertEqual(self.observed(item["id"])["pickup"]["captain_ids"], [self.destination])
        with self.assertRaises(ValueError):
            shift.launch(self.api, self.config, self.charter, self.source, item["id"])
        self.expire(self.destination)
        self.assertEqual(self.observed(item["id"])["pickup"]["captain_ids"], [self.source])

    def test_several_items_move_together_or_not_at_all(self):
        first, second = self.item()["id"], self.item()["id"]
        self.assertEqual(self.handoff(first, "0" * 32 + "--missing")[0], 404)
        self.assertNotIn("handoff", {key for key, value in self.observed(first).items() if value})
        self.assertEqual({row["item_id"] for row in self.handed(first, second)["items"]}, {first, second})
        self.assertCountEqual(shift.status(self.api, self.charter, self.destination)["owner_handoffs"], [first, second])

        # A later decision wins, and the same writer rules follow it to the next Captain.
        third = self.captain("third-session")
        self.handed(first, to=third)
        self.assertEqual(shift.status(self.api, self.charter, self.destination)["owner_handoffs"], [second])
        self.assertEqual(self.observed(first)["pickup"]["captain_ids"], [third])

    def test_whole_live_shift_moves_and_ends_the_source(self):
        launch = self.launched()
        queued = self.item()["id"]
        self.handed(queued, to=self.source)
        receipt = self.handed(source=self.source, key="whole-shift")
        self.assertEqual({row["item_id"] for row in receipt["items"]}, {launch["item_id"], queued})
        self.assertEqual(receipt["source_captain_id"], self.source)
        ended = self.api(f"/v1/captains/{self.source}")
        self.assertEqual(ended["state"], "ended")
        self.assertIn(self.destination, ended["handoff_note"])
        status, refusal = self.heartbeat(self.source)
        self.assertEqual(status, 409)
        self.assertIn("The owner handed this shift to another Captain", refusal["detail"])

        # The ended source may still report the session it launched, and nothing else.
        self.update(launch["writer"]["id"], self.source, state="stopped")
        with self.assertRaises(ValueError):
            self.replace(launch, self.source)
        self.assertEqual(self.replace(launch)["writer"]["captain_id"], self.destination)
        self.assertEqual(self.handoff(source=self.source, key="whole-shift"), (200, receipt))
        self.assertEqual(self.handoff(source=self.source)[0], 409)

    def test_second_handoff_still_knows_who_launched_the_writer(self):
        launch = self.launched()
        with mock.patch("phalanx.shift.socket.gethostname", return_value="second-machine"):
            middle, last = self.captain("middle-session"), self.captain("last-session")
            for captain in (middle, last):
                shift.heartbeat(self.api, self.charter, captain, config=self.config)
        for captain in (middle, last):
            row = self.handed(launch["item_id"], to=captain)["items"][0]
            self.assertEqual(row["source_captain_id"], self.source)
            self.assertIn("It runs on second-machine", " ".join(row["limits"]))
        self.assertEqual(self.request(self.route, RUNNER, {
            "captain_id": middle, "writer_id": launch["writer"]["id"], "state": "stopped"}, method="PATCH")[0], 409)
        self.update(launch["writer"]["id"], self.source, state="stopped")
        self.assertEqual(self.replace(launch, last)["writer"]["captain_id"], last)

    def test_retiring_a_stale_captain_keeps_who_launched_its_writers(self):
        def native(digit, machine):
            reference = f"ghapp://sessions/{digit * 8}-2222-3333-4444-555555555555"
            with mock.patch("phalanx.shift.socket.gethostname", return_value=machine):
                captain = self.captain(reference)
                shift.heartbeat(self.api, self.charter, captain, config=self.config)
            return captain, reference

        def retire(stale, reference, acting):
            self.expire(stale)
            status, receipt = self.request(f"/v1/captains/{stale}/retire", RUNNER, {
                "captain_id": acting, "session_ref": reference, "runtime": "copilot-app",
                "session_id": reference.rsplit("/", 1)[1], "observed_at": datetime.now(UTC).isoformat(),
                "expected_heartbeat_at": self.api(f"/v1/captains/{stale}")["heartbeat_at"],
                "outcome": "not_found", "evidence": "Native lookup reports not found"})
            self.assertEqual((status, receipt.get("transferred_to")), (200, acting), receipt)

        self.source, reference = native("a", "launch-machine")
        launcher, launch = self.source, self.launched()
        second, second_reference = native("b", "second-machine")
        third, _ = native("c", "third-machine")
        retire(launcher, reference, second)
        retire(second, second_reference, third)
        self.assertEqual(self.observed(launch["item_id"])["writer"]["captain_id"], third)
        row = self.handed(launch["item_id"])["items"][0]
        self.assertEqual(row["source_captain_id"], launcher)
        self.assertIn("unpushed changes on launch-machine", " ".join(row["limits"]))
        self.assertEqual(self.observed(launch["item_id"])["handoff"]["source_captain_id"], launcher)

    def test_returned_writer_is_managed_normally_by_its_launcher(self):
        launch = self.launched()
        self.handed(launch["item_id"])
        self.assertEqual(self.handed(launch["item_id"], to=self.source)["items"][0]["limits"], [])
        # That holds only for the launcher, not for another Captain recovering the item.
        self.expire(self.source)
        with self.assertRaisesRegex(ValueError, "handed over while busy"):
            self.replace(launch, self.captain("recovering-session"))
        self.assertEqual(self.heartbeat(self.source)[0], 200)
        self.assertEqual(self.replace(launch, self.source)["writer"]["captain_id"], self.source)

    def test_shift_handoff_leaves_work_another_captain_recovered(self):
        item = self.item()
        self.handed(item["id"])
        self.expire(self.destination)
        recovered = shift.launch(self.api, self.config, self.charter, self.source, item["id"])
        self.assertEqual(self.heartbeat(self.destination)[0], 200)
        receipt = self.handed(source=self.destination, to=self.captain("third-session"))
        self.assertEqual(receipt["items"], [])
        self.assertEqual(self.observed(item["id"])["writer"]["captain_id"], recovered["writer"]["captain_id"])

    def test_unconfirmed_launch_cannot_be_duplicated(self):
        item = self.item()
        launch = shift.launch(self.api, self.config, self.charter, self.source, item["id"])
        self.route = f"/v1/items/{item['id']}/executions/{launch['execution_id']}/writer"
        receipt = self.handed(item["id"])
        self.assertIn("launch is unconfirmed", " ".join(receipt["items"][0]["limits"]))
        with self.assertRaisesRegex(ValueError, "handed over while launching"):
            self.replace(launch)
        # The source's launch was already on its way: its session becomes the one retained writer.
        late = self.update(launch["writer"]["id"], self.source, session_id="late-session")
        self.assertEqual((late["writer"]["captain_id"], late["writer"]["session_id"]),
                         (self.destination, "late-session"))
        self.assertEqual(self.open_writers(item["id"]), [launch["writer"]["id"]])

    def test_cross_runtime_handoff_names_what_the_new_captain_cannot_do(self):
        launch = self.launched()
        other = {**self.config, "runtime": "other-runtime"}
        with mock.patch("phalanx.shift.socket.gethostname", return_value="second-machine"):
            destination = self.captain("other-runtime-session", runtime="other-runtime")
            unmapped = self.captain("unmapped-session", runtime="other-runtime", repositories={})
            shift.heartbeat(self.api, self.charter, destination, config=other)
        with mock.patch("phalanx.shift.socket.gethostname", return_value="first-machine"):
            shift.heartbeat(self.api, self.charter, self.source, config=self.config)
        receipt = self.handed(launch["item_id"], to=destination)
        self.assertEqual(receipt["destination_runtime"], "other-runtime")
        limits = " ".join(receipt["items"][0]["limits"])
        self.assertIn("cannot inspect, message or stop the any-runtime writer session", limits)
        self.assertIn("It runs on second-machine", limits)
        self.assertNotIn("cannot start a writer", limits)

        self.update(launch["writer"]["id"], self.source, state="stopped")
        replacement = self.replace(launch, destination, other)
        self.assertEqual(replacement["writer"]["runtime"], "other-runtime")
        self.assertEqual(self.open_writers(launch["item_id"]), [replacement["writer"]["id"]])

        # The next Captain is still told where the worktree is, even though that writer has ended.
        self.update(replacement["writer"]["id"], destination, session_id="other-session", state="stopped")
        self.assertEqual(self.request(self.route + "/withdraw", RUNNER, {
            "captain_id": destination, "writer_id": replacement["writer"]["id"], "reason": "quota",
            "stopped": True})[0], 200)
        row = self.handed(launch["item_id"])["items"][0]
        self.assertIsNone(row["writer"])
        self.assertIn("cannot reach the worktree and unpushed changes on second-machine", " ".join(row["limits"]))

        # Repository trust is not granted: a Captain without the repository is told so and stays refused.
        queued = self.item()["id"]
        limits = " ".join(self.handed(queued, to=unmapped)["items"][0]["limits"])
        self.assertIn("It cannot start a writer: repository repo is not configured on its machine", limits)
        self.assertNotIn("checkout", limits)
        self.assertFalse(self.observed(queued)["pickup"]["eligible"])

    def test_only_the_owner_hands_work_off(self):
        launch = self.launched()
        item_id = launch["item_id"]
        writer_token = credential(Path(launch["worktree"]))[1]
        for token in (None, RUNNER, writer_token):
            self.assertIn(self.handoff(item_id, token=token)[0], (401, 403))
        # A Captain holding the owner token still cannot ask for itself through the shift client.
        for header in ("X-Phalanx-Captain-ID", "X-Phalanx-Captain-Session"):
            self.assertEqual(self.handoff(item_id, headers={header: self.destination})[0], 403)
        forged = self.request(f"/v1/items/{item_id}/captain-actions", RUNNER, {
            "captain_id": self.destination, "action": "owner_handoff", "reason": "The owner told me so"})
        self.assertEqual(forged[0], 409, forged[1])
        self.assertIsNone(self.observed(item_id).get("handoff"))
        self.assertEqual(self.observed(item_id)["writer"]["captain_id"], self.source)

    def test_replay_and_invalid_requests(self):
        item_id = self.item()["id"]
        status, receipt = self.handoff(item_id, key="once")
        self.assertEqual(status, 200, receipt)
        self.assertEqual(self.handoff(item_id, key="once"), (200, receipt))
        self.assertEqual(self.handoff(item_id, key="once", to=self.source)[0], 409)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM captain_actions WHERE action='owner_handoff'").fetchone(), (1,))

        # A late replay returns its receipt without undoing a newer decision.
        self.handed(item_id, to=self.source)
        self.assertEqual(self.handoff(item_id, key="once"), (200, receipt))
        self.assertEqual(self.observed(item_id)["handoff"]["destination_captain_id"], self.source)

        self.assertEqual(self.request("/v1/handoffs", OWNER, {
            "destination_captain_id": self.destination, "item_ids": [item_id]})[0], 422)
        self.assertEqual(self.handoff()[0], 422)
        self.assertEqual(self.handoff(item_id, source=self.source)[0], 422)
        self.assertEqual(self.handoff(item_id, item_id)[0], 422)
        self.assertEqual(self.handoff(item_id, to="missing")[0], 404)
        self.assertEqual(self.handoff(source=self.destination)[0], 409)
        self.expire(self.destination)
        self.assertEqual(self.handoff(item_id)[0], 409)

    def test_shift_handoff_serializes_against_the_source_heartbeat(self):
        start = Barrier(2)

        def race(run):
            start.wait(timeout=10)
            return run()[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            handed = pool.submit(race, lambda: self.handoff(source=self.source))
            beat = pool.submit(race, lambda: self.heartbeat(self.source))
            self.assertEqual(handed.result(), 200)
            self.assertIn(beat.result(), (200, 409))
        self.assertEqual(self.api(f"/v1/captains/{self.source}")["state"], "ended")

    def cli(self, *arguments, terminal="yes\n"):
        stdin = io.StringIO("yes\n") if terminal is None else Terminal(terminal)
        with mock.patch("sys.stdin", stdin):
            return run_cli(["handoff", *arguments], env={"PHALANX_OWNER_TOKEN": OWNER, "PHALANX_API_URL": self.url,
                                                         "PHALANX_RUNNER_TOKEN": ""})

    def test_cli_needs_the_owner_at_a_terminal(self):
        item_id = self.item()["id"]
        for terminal, expected in ((None, "agents cannot grant it to themselves"), ("no\n", "Nothing was handed off")):
            with self.subTest(terminal=terminal):
                refused = self.cli(item_id, "--to", self.destination, terminal=terminal)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(expected, refused.stderr)
        self.assertIsNone(self.observed(item_id).get("handoff"))
        self.assertNotEqual(self.cli("--to", self.destination).returncode, 0)

        result = self.cli(item_id, "--to", self.destination, "--reason", "Quota", "--key", "cli-key")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual((receipt["reason"], receipt["items"][0]["item_id"]), ("Quota", item_id))
        self.assertIn("cli-key", result.stderr)
        replay = self.cli(item_id, "--to", self.destination, "--reason", "Quota", "--key", "cli-key")
        self.assertEqual(json.loads(replay.stdout), receipt)

        whole = self.cli("--from", self.source, "--to", self.destination)
        self.assertEqual(whole.returncode, 0, whole.stderr)
        self.assertEqual(self.api(f"/v1/captains/{self.source}")["state"], "ended")


if __name__ == "__main__":
    unittest.main()
