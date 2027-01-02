from argparse import Namespace
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import json
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from phalanx import shift_archive, shift_cli, usage_collection, work_cli
from phalanx.api_client import APIError

from fixtures import OWNER, RUNNER, SharedServerFixture, digest, connect


class UsageTest(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.ok("/v1/repositories", OWNER, {"id": "repo", "remote": "https://github.com/e/r.git"})
        self.captain = self.ok("/v1/captains", RUNNER, {
            "session_ref": "native-captain", "charter_revision": "c1",
            "pickup": {"repositories": {"repo": None}}}, code=201)["id"]
        self.item, self.execution, self.writer, self.token = self.register("native-writer")

    def ok(self, route, token=OWNER, body=None, code=200, **options):
        status, response = self.request(route, token, body, **options)
        self.assertEqual(status, code, response)
        return response

    def register(self, session, item=None, replaces=None, runtime="native-app"):
        if item is None:
            data = self.ok("/v1/items", OWNER, {
                "repository_id": "repo", "goal": "Measure only this writer", "target": "report"}, code=201)
            item, execution = data["id"], data["execution"]["id"]
        else:
            data = self.ok(f"/v1/items/{item}")
            execution = data["execution"]["id"]
        version = self.ok(f"/v1/items/{item}")["execution"]["version"]
        token = token_urlsafe(32)
        binding = self.ok(f"/v1/items/{item}/executions/{execution}/writer", RUNNER, {
            "captain_id": self.captain, "runtime": runtime,
            "expected_version": version, "nonce": token_urlsafe(16), "token_digest": digest(token),
            **({"replaces": replaces, "replaced_stopped": True} if replaces else {})})
        writer = binding["writer"]["id"]
        self.ok(f"/v1/items/{item}/executions/{execution}/writer", RUNNER, {
            "captain_id": self.captain, "writer_id": writer, "session_id": session}, method="PATCH")
        return item, execution, writer, token

    def snapshot(self, **fields):
        binding = self.ok("/v1/writer", self.token)
        start = binding["writer"]["confirmed_at"]
        now = datetime.now(UTC).isoformat()
        return {
            "runtime": "native-app", "provider": "provider-a", "account": "authorized-account",
            "origin": "native-history-local", "session_id": "native-writer",
            "source": "app_session_metadata", "source_version": "fixture-v1", "epoch": "session-created",
            "model": None, "sequence": 1, "window_start": start, "cutoff": now, "observed_at": now,
            "scope": "item_exclusive", "status": "pending_final", "reason": "Last native turn not observed",
            "tokens": {"input": 10, "output": 0, "cache_read": None, "cache_write": None,
                       "reasoning": None, "total": None}, "credits": None, "money": None, **fields,
        }

    def detail(self, execution=None):
        return self.ok(f"/v1/operator/executions/{execution or self.execution}/timeline")

    def lifecycle(self):
        with connect(self.path, mode="ro") as db:
            return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]
                    for table in ("executions", "attempts", "writers", "dispatch_settings",
                                  "transition_history", "flags")}

    def coordinator_route(self, writer=None, item=None, execution=None):
        return (f"/v1/items/{item or self.item}/executions/{execution or self.execution}"
                f"/writers/{writer or self.writer}/usage")

    def finish(self):
        for field in ({"report_markdown": "# Report\n"},
                      {"report_revision": digest("# Report\n")},
                      {"report_revision": digest("# Report\n")}):
            binding = self.ok("/v1/writer", self.token)
            self.ok(f"/v1/items/{self.item}/executions/{self.execution}/result", self.token, {
                "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
                "expected_version": binding["version"], "outcome": "succeeded", **field})

    def test_cumulative_replay_zero_partial_and_no_lifecycle_side_effects(self):
        snapshot = self.snapshot()
        before = self.lifecycle()
        with connect(self.path, mode="ro") as db:
            change = db.execute("SELECT token FROM operator_change").fetchone()[0]
        self.ok("/v1/writer/usage", self.token, snapshot)
        recovered = self.ok("/v1/writer", self.token)["usage"]
        self.assertEqual(recovered["sequence"], 1)
        self.assertEqual(recovered["snapshot"]["tokens"]["output"], 0)
        self.assertFalse(self.ok("/v1/writer/usage", self.token, snapshot)["accepted"])
        self.assertEqual(before, self.lifecycle())
        with connect(self.path, mode="ro") as db:
            self.assertNotEqual(change, db.execute("SELECT token FROM operator_change").fetchone()[0])
        usage = self.detail()["usage"]
        self.assertEqual(usage["execution"]["tokens"]["input"], 10)
        self.assertEqual(usage["execution"]["tokens"]["output"], 0)
        self.assertIsNone(usage["execution"]["tokens"]["cache_write"])
        self.assertEqual(usage["execution"]["covered_sessions"], 1)
        self.assertEqual(usage["execution"]["status"], "pending_final")
        self.ok("/v1/writer/usage", self.token, dict(snapshot, sequence=0), code=409)
        self.ok("/v1/writer/usage", self.token, dict(snapshot, sequence=2, tokens={"input": 9}), code=409)
        newer = deepcopy(snapshot)
        newer.update(sequence=2, tokens={**snapshot["tokens"], "input": 20})
        self.ok("/v1/writer/usage", self.token, newer)
        self.assertEqual(self.detail()["usage"]["execution"]["tokens"]["input"], 20)
        self.assertEqual(before, self.lifecycle())

    def test_authorization_and_series_identity_are_fenced(self):
        snapshot = self.snapshot()
        _, _, _, other_token = self.register("other-native")
        self.ok("/v1/writer/usage", other_token, snapshot, code=409)
        self.ok(self.coordinator_route(), self.token, {
            "captain_id": self.captain, "snapshot": snapshot}, code=403)
        other_captain = self.ok("/v1/captains", RUNNER, {
            "session_ref": "other", "charter_revision": "c1"}, code=201)["id"]
        self.ok(self.coordinator_route(), RUNNER, {
            "captain_id": other_captain, "snapshot": snapshot}, code=403)
        self.ok(self.coordinator_route(item="wrong"), RUNNER, {
            "captain_id": self.captain, "snapshot": snapshot}, code=404)
        self.ok("/v1/writer/usage", self.token, snapshot)
        for name, value in (("origin", "mirror"), ("epoch", "reset"), ("model", "partition"),
                            ("account", "other"), ("scope", "session_lifetime")):
            self.ok("/v1/writer/usage", self.token, dict(snapshot, sequence=2, **{name: value}), code=409)
        for tokens in ({"input": -1}, {"input": True}, {"input": 1.5}, {"cost": 3}):
            self.ok("/v1/writer/usage", self.token, dict(snapshot, tokens=tokens), code=422)
        self.ok("/v1/writer/usage", self.token, dict(snapshot, prompt="private"), code=422)

    def test_acquisition_failure_retains_numbers_without_blocking_work(self):
        snapshot = self.snapshot()
        self.ok("/v1/writer/usage", self.token, snapshot)
        before = self.lifecycle()
        self.ok("/v1/writer/usage", self.token, dict(
            snapshot, sequence=2, status="unavailable", tokens={}, reason="Metadata access unavailable; retry next native pass"))
        row = self.detail()["usage"]
        self.assertEqual(row["execution"]["tokens"]["input"], 10)
        self.assertEqual(row["execution"]["status"], "partial")
        self.assertIn("Metadata access", row["sessions"][0]["reason"])
        self.assertEqual(before, self.lifecycle())

    def test_initial_acquisition_failure_is_not_an_observed_zero(self):
        snapshot = self.snapshot(tokens={})
        self.ok("/v1/writer/usage", self.token, snapshot, code=422)
        snapshot.update(status="unavailable", reason="Native App export missing; retry after hook becomes available")
        self.ok("/v1/writer/usage", self.token, snapshot)
        usage = self.detail()["usage"]
        self.assertEqual(usage["execution"]["covered_sessions"], 0)
        self.assertIsNone(usage["execution"]["tokens"]["input"])
        self.assertIn("export missing", usage["sessions"][0]["reason"])
        self.assertEqual(usage["sessions"][0]["acquisition_error"]["provider"], "provider-a")

    def test_observation_during_attempt_free_wait_does_not_reacquire_capacity(self):
        snapshot = self.snapshot()
        binding = self.ok("/v1/writer", self.token)
        self.ok(f"/v1/items/{self.item}/executions/{self.execution}/result", self.token, {
            "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
            "expected_version": binding["version"], "outcome": "needs_input",
            "question": {"prompt": "Synthetic external wait", "handoff": "Usage remains nonblocking"}})
        waiting = self.ok("/v1/writer", self.token)
        self.assertIsNone(waiting["writer"]["attempt_id"])
        before = self.lifecycle()
        self.ok("/v1/writer/usage", self.token, snapshot)
        self.assertEqual(before, self.lifecycle())
        self.assertEqual(self.detail()["usage"]["execution"]["tokens"]["input"], 10)

    def test_late_observation_does_not_revive_ended_writer_or_advance_execution(self):
        snapshot = self.snapshot()
        self.ok("/v1/writer/usage", self.token, snapshot)
        self.finish()
        with connect(self.path, mode="ro") as db:
            ended_at = db.execute("SELECT ended_at FROM writers WHERE id=?", (self.writer,)).fetchone()[0]
        snapshot.update(sequence=2, cutoff=ended_at, observed_at=datetime.now(UTC).isoformat(),
                        status="observed", reason="Final bounded source refresh")
        before = self.lifecycle()
        self.ok("/v1/writer/usage", self.token, snapshot, code=401)
        successor = self.ok("/v1/captains", RUNNER, {
            "session_ref": "successor", "charter_revision": "c1",
            "pickup": {"repositories": {"repo": None}}}, code=201)["id"]
        before = self.lifecycle()
        self.ok(self.coordinator_route(), RUNNER, {"captain_id": successor, "snapshot": snapshot})
        self.assertEqual(before, self.lifecycle())
        self.assertEqual(self.detail()["usage"]["execution"]["status"], "observed")
        snapshot.update(sequence=3, cutoff=datetime.now(UTC).isoformat(),
                        observed_at=datetime.now(UTC).isoformat())
        self.ok(self.coordinator_route(), RUNNER, {"captain_id": self.captain, "snapshot": snapshot}, code=409)

    def test_completed_single_writer_collection_publishes_tokens_and_credit_provenance(self):
        api = lambda route, body=None: self.ok(route, RUNNER, body)
        for runtime in ("codex", "copilot-app"):
            with self.subTest(runtime=runtime), TemporaryDirectory() as directory:
                session = runtime + "-completed-session"
                self.item, self.execution, self.writer, self.token = self.register(session, runtime=runtime)
                self.finish()
                pending, = self.ok(f"/v1/captains/{self.captain}", RUNNER)["usage_backfill"]
                self.assertEqual(pending["writer_id"], self.writer)
                session_view = self.detail()["usage"]["sessions"][0]
                self.assertTrue(session_view["unique_binding"])
                created = datetime.fromisoformat(session_view["created_at"])
                if runtime == "codex":
                    # Whole-second provider metadata needs an unambiguous close boundary.
                    with connect(self.path) as connection:
                        created -= timedelta(seconds=2)
                        connection.execute("UPDATE writers SET created_at=? WHERE id=?", (created.isoformat(), self.writer))
                provider_file = None
                if runtime == "copilot-app":
                    provider_file = Path(directory) / "native-aggregate.json"
                    provider_file.write_text(json.dumps({
                        "session_id": session, "session_created_at": created.isoformat(),
                        "cutoff": session_view["ended_at"], "last_event_at": session_view["ended_at"],
                        "events": 2, "input_tokens": 100, "output_tokens": 12,
                        "credit_events": 2, "total_nano_aiu": 1245000000, "source_version": "fixture app build",
                    }), encoding="utf-8")
                args = Namespace(file=None, native=provider_file, unavailable=None,
                                 item=self.item, execution=self.execution, writer=self.writer, captain=self.captain)
                metadata = {"thread": {"id": session, "createdAt": int(created.timestamp()),
                                       "updatedAt": int(created.timestamp()) + 1, "status": {"type": "notLoaded"}}}
                result = {"threadUsage": {"threadId": session, "estimatedUsageCreditsMicros": 1245000,
                                          "groups": [{"inputTokens": 100, "outputTokens": 12}]}}
                history = {"data": [{"status": "completed", "completedAt": int(created.timestamp()) + 1,
                                     "items": []}]}
                before = self.lifecycle()
                with patch("phalanx.usage_collection.codex_read", return_value=([result, metadata, history], "fixture")):
                    self.assertTrue(shift_cli._usage_command(api, args, {"runtime": runtime})["accepted"])
                    self.assertFalse(shift_cli._usage_command(api, args, {"runtime": runtime})["accepted"])
                self.assertEqual(self.lifecycle(), before)
                self.assertEqual(self.ok(f"/v1/captains/{self.captain}", RUNNER)["usage_backfill"], [])
                usage = self.detail()["usage"]
                for view in ("item", "execution"):
                    self.assertEqual(usage[view]["status"], "observed")
                    self.assertEqual(usage[view]["tokens"]["input"], 100)
                    self.assertEqual(usage[view]["tokens"]["output"], 12)
                    self.assertEqual(usage[view]["credits_status"], "final")
                credits = usage["sessions"][0]["snapshot"]["credits"]
                self.assertEqual(credits["basis"], "estimated" if runtime == "codex" else "provider_reported")
                self.assertEqual(float(credits["amount"]), 1.245)
                for view in ("item", "execution"):
                    self.assertEqual(usage[view]["credits"], credits)

    def test_copilot_aggregate_timestamps_are_independent_of_the_submission_clock(self):
        session = "copilot-skewed-writer"
        _, _, _, token = self.register(session, runtime="copilot-app")
        writer = self.ok("/v1/writer", token)["writer"]
        cutoff = (datetime.fromisoformat(writer["created_at"]) - timedelta(minutes=2)).isoformat()
        with connect(self.path) as db:
            db.execute("UPDATE writers SET created_at=? WHERE id=?", (cutoff, writer["id"]))
        path = self.path.parent / "copilot-row.json"
        args = Namespace(work_command="usage", file=None, native=path)

        def write_aggregate(through):
            path.write_text(json.dumps({
                "session_id": session, "session_created_at": cutoff, "window_start": cutoff,
                "cutoff": through, "last_event_at": cutoff, "events": 1, "input_tokens": 10,
                "output_tokens": 2, "credit_events": 0, "source_version": "fixture app build",
            }), encoding="utf-8")

        write_aggregate(cutoff)
        future = datetime.now(UTC) + timedelta(hours=1)
        with (patch.object(work_cli, "credential", return_value=(self.url, token)),
              patch.object(usage_collection, "datetime", wraps=datetime) as writer_clock,
              redirect_stdout(StringIO())):
            writer_clock.now.return_value = future
            work_cli.run_work(args)
            received = self.ok("/v1/writer", token)["usage"]["snapshot"]
            self.assertEqual(datetime.fromisoformat(received["observed_at"]), datetime.fromisoformat(cutoff))
            self.assertEqual(received["tokens"]["input"], 10)

            # Older clients could record a later observation for the same cutoff.
            legacy_time = writer["confirmed_at"]
            self.ok("/v1/writer/usage", token, dict(received, sequence=2, observed_at=legacy_time))
            work_cli.run_work(args)
            received = self.ok("/v1/writer", token)["usage"]["snapshot"]
            self.assertEqual((received["sequence"], datetime.fromisoformat(received["observed_at"])),
                             (3, datetime.fromisoformat(legacy_time)))

            # A host clock 10 s ahead of the server stays within the skew tolerance.
            fast = datetime.now(UTC) + timedelta(seconds=10)
            write_aggregate(fast.isoformat())
            work_cli.run_work(args)
            received = self.ok("/v1/writer", token)["usage"]["snapshot"]
            self.assertEqual((received["sequence"], datetime.fromisoformat(received["observed_at"])), (4, fast))

            write_aggregate((datetime.now(UTC) + timedelta(minutes=2)).isoformat())
            with self.assertRaisesRegex(APIError, "Usage observation cannot be in the future") as rejected:
                work_cli.run_work(args)
            self.assertEqual(rejected.exception.status, 422)

    def test_copilot_archive_check_and_captain_backfill_after_archive(self):
        session = "copilot-backfill"
        self.item, self.execution, self.writer, self.token = self.register(session, runtime="copilot-app")
        runner = lambda route, body=None, method=None: self.ok(route, RUNNER, body, method=method)
        archive_route = f"/v1/session-archives?session_id={session}"
        captain_route = f"/v1/captains/{self.captain}"

        with TemporaryDirectory() as directory:
            path = Path(directory) / "row.json"
            bound = self.ok("/v1/writer", self.token)["writer"]

            def aggregate(cutoff, tokens, nano_aiu=None):
                path.write_text(json.dumps({
                    "session_id": session, "session_created_at": bound["created_at"],
                    "window_start": bound["created_at"], "cutoff": cutoff, "last_event_at": cutoff,
                    "events": 2, "input_tokens": tokens, "output_tokens": 4, "source_version": "fixture build",
                    "credit_events": 2 if nano_aiu is not None else 0, "total_nano_aiu": nano_aiu,
                }), encoding="utf-8")

            aggregate(datetime.now(UTC).isoformat(), 12, 12_000_000)
            provisional = usage_collection.active_snapshot(
                lambda route: self.ok(route, self.token), native_file=path)
            self.assertEqual(provisional["status"], "pending_final")
            self.ok("/v1/writer/usage", self.token, provisional)
            self.finish()
            view = runner(captain_route)
            pending, = view["usage_backfill"]
            self.assertEqual(pending["usage_series"], self.detail()["usage"]["sessions"][0]["snapshot"])
            self.assertEqual(runner(archive_route)["usage_backfill"], [pending])
            config = {"repositories": {"repo": {"checkout": directory, "base_branch": "main"}}, "worktrees": directory}
            with (patch.object(shift_archive, "WorkspaceManager") as manager,
                  patch.object(shift_archive, "_archive_preservation") as preservation):
                manager.return_value.inspect.return_value.path = Path(directory)
                archive_check = shift_archive.archive_check(
                    runner, config, {"repositories": {"repo": None}}, session, "native-captain", item_id=self.item)
                self.assertTrue(archive_check["can_archive"])
                preservation.assert_called_once_with(
                    Path(directory), "main", completed=None, workspace=manager.return_value.inspect.return_value,
                    read_only=False)
            shift_archive.archive_result(runner, session, "archived", "Already archived natively", "native-captain")
            view = runner(captain_route)
            self.assertEqual(view["ended_writers"], [])
            archived, = view["usage_backfill"]
            self.assertEqual(archived, {**pending, "archive_outcome": "archived"})
            ended = datetime.fromisoformat(archived["ended_at"])
            aggregate(ended.astimezone(timezone(timedelta(hours=20))).isoformat(), 20)
            args = Namespace(file=None, native=path, unavailable=None,
                             item=self.item, execution=self.execution, writer=self.writer, captain=self.captain)
            self.assertTrue(shift_cli._usage_command(runner, args, {"runtime": "copilot-app"})["accepted"])
        self.assertEqual(runner(captain_route)["usage_backfill"], [])
        usage = self.detail()["usage"]
        for view in ("execution", "item"):
            self.assertEqual(usage[view]["status"], "observed")
            self.assertEqual(usage[view]["tokens"]["input"], 20)
            self.assertNotIn("credits", usage[view])
        writer_usage = usage["sessions"][0]
        self.assertIsNone(writer_usage["snapshot"]["credits"])
        self.assertEqual(writer_usage["prior_credits"], {
            "quantity": provisional["credits"], "through": provisional["cutoff"].replace("+00:00", "Z"),
        })

    def test_unavailable_final_acquisition_clears_backfill(self):
        runner = lambda route, body=None, method=None: self.ok(route, RUNNER, body, method=method)
        for runtime in ("copilot-app", "codex"):
            with self.subTest(runtime=runtime):
                session = runtime + "-no-history"
                self.item, self.execution, self.writer, self.token = self.register(session, runtime=runtime)
                if runtime == "codex":
                    # Writers that self-reported before ending stay pending until a final cutoff.
                    self.ok("/v1/writer/usage", self.token, self.snapshot(
                        runtime="codex", session_id=session, status="observed", reason="Self-reported"))
                self.finish()
                pending, = runner(f"/v1/captains/{self.captain}")["usage_backfill"]
                self.assertEqual(pending["writer_id"], self.writer)
                args = Namespace(file=None, native=None,
                                 unavailable="Native history expired", item=self.item, execution=self.execution,
                                 writer=self.writer, captain=self.captain)
                self.assertTrue(shift_cli._usage_command(runner, args, {"runtime": runtime})["accepted"])
                self.assertEqual(runner(f"/v1/session-archives?session_id={session}")["usage_backfill"], [])
                usage = self.detail()["usage"]
                if runtime != "codex":
                    self.assertIsNone(usage["item"]["tokens"]["input"])
                self.assertEqual(usage["sessions"][0]["reason"], "Native history expired")

    def test_copilot_final_partial_counter_and_explicit_reconciliation(self):
        runner = lambda route, body=None: self.ok(route, RUNNER, body)
        config = {"runtime": "copilot-app"}
        for reconcile in (False, True):
            with self.subTest(reconcile=reconcile), TemporaryDirectory() as directory:
                session_id = f"copilot-partial-{reconcile}"
                self.item, self.execution, self.writer, self.token = self.register(session_id, runtime="copilot-app")
                bound = self.ok("/v1/writer", self.token)["writer"]
                path = Path(directory) / "row.json"
                row = {
                    "session_id": session_id, "session_created_at": bound["created_at"],
                    "window_start": bound["created_at"], "events": 2, "credit_events": 2,
                    "total_nano_aiu": 1_000_000_000, "input_tokens": 10, "input_tokens_events": 2,
                    "output_tokens": 5, "output_tokens_events": 2, "reasoning_tokens": 4, "reasoning_tokens_events": 2,
                    "cache_read_tokens_events": 0, "cache_write_tokens_events": 0, "source_version": "fixture build",
                }

                def write_row(cutoff):
                    path.write_text(json.dumps(dict(row, cutoff=cutoff, last_event_at=cutoff)), encoding="utf-8")

                write_row(datetime.now(UTC).isoformat())
                provisional = usage_collection.active_snapshot(lambda route: self.ok(route, self.token), native_file=path)
                self.ok("/v1/writer/usage", self.token, provisional)
                self.finish()
                ended = self.detail()["usage"]["sessions"][0]["ended_at"]
                if reconcile:
                    failure = usage_collection.finished_snapshot(
                        runner, item=self.item, execution=self.execution, writer=self.writer, config=config,
                        unavailable="Final native usage not available")
                    runner(self.coordinator_route(), {"captain_id": self.captain, "snapshot": failure})

                row.update(events=3, credit_events=3, total_nano_aiu=2_000_000_000, input_tokens=15,
                           input_tokens_events=3, output_tokens=7, output_tokens_events=3)
                write_row(ended)
                final = usage_collection.finished_snapshot(
                    runner, item=self.item, execution=self.execution, writer=self.writer, config=config,
                    native_file=path, reconcile_unavailable=reconcile)
                body = {"captain_id": self.captain, "snapshot": final, "reconcile_unavailable": reconcile}
                self.ok(self.coordinator_route(), RUNNER,
                        dict(body, snapshot=dict(final, tokens={**final["tokens"], "input": 9})), code=409)
                coverage = deepcopy(final["token_coverage"])
                coverage["reasoning"]["subtotal"] = 3
                self.ok(self.coordinator_route(), RUNNER,
                        dict(body, snapshot=dict(final, token_coverage=coverage)), code=409)
                coverage = {**final["token_coverage"], "reasoning": {"events": 3, "measured": 0}}
                self.ok(self.coordinator_route(), RUNNER,
                        dict(body, snapshot=dict(final, token_coverage=coverage)), code=409)
                coverage = {**final["token_coverage"], "reasoning": {"events": 3, "measured": 1, "subtotal": 4}}
                self.ok(self.coordinator_route(), RUNNER,
                        dict(body, snapshot=dict(final, token_coverage=coverage)), code=409)
                if reconcile:
                    self.ok(self.coordinator_route(), RUNNER, dict(body, reconcile_unavailable=False), code=409)
                    before_end = (datetime.fromisoformat(ended) - timedelta(microseconds=1)).isoformat()
                    self.ok(self.coordinator_route(), RUNNER, dict(body, snapshot=dict(final, cutoff=before_end)), code=409)

                before = self.lifecycle()
                args = Namespace(file=None, native=path, unavailable=None, reconcile_unavailable=reconcile,
                                 item=self.item, execution=self.execution, writer=self.writer, captain=self.captain)
                self.assertTrue(shift_cli._usage_command(runner, args, config)["accepted"])
                self.assertFalse(runner(self.coordinator_route(), body)["accepted"])
                self.assertFalse(shift_cli._usage_command(runner, args, config)["accepted"])
                self.assertEqual(before, self.lifecycle())
                usage = self.detail()["usage"]
                record, = usage["sessions"]
                self.assertTrue(record["final"])
                self.assertIsNone(record["acquisition_error"])
                self.assertIsNone(record["snapshot"]["tokens"]["reasoning"])
                self.assertEqual(record["snapshot"]["token_coverage"]["reasoning"],
                                 {"events": 3, "measured": 2, "subtotal": 4})
                self.assertEqual(usage["execution"]["incomplete_token_sessions"]["reasoning"], 1)
                self.assertEqual(usage["execution"]["tokens"]["input"], 15)
                self.assertEqual(usage["execution"]["tokens"]["output"], 7)
                self.assertEqual(usage["execution"]["credits"]["amount"], "2")
                self.assertEqual(usage["execution"]["credits_status"], "final")
                if reconcile:
                    audit = record["reconciliation"]
                    self.assertEqual(audit["captain_id"], self.captain)
                    self.assertEqual(audit["sequence"], final["sequence"])
                    self.assertEqual(audit["superseded"]["reason"], failure["reason"])

    def test_backfill_includes_observed_usage_from_any_runtime(self):
        routes = ("/v1/session-archives?session_id=native-writer", f"/v1/captains/{self.captain}")
        provisional = self.snapshot()
        self.ok("/v1/writer/usage", self.token, provisional)
        for route in routes:
            self.assertEqual(self.ok(route, RUNNER)["usage_backfill"], [])

        self.finish()
        for route in routes:
            pending, = self.ok(route, RUNNER)["usage_backfill"]
            self.assertEqual(pending["writer_id"], self.writer)
            self.assertEqual(pending["usage_series"]["runtime"], "native-app")

        final = dict(provisional, sequence=2, status="observed", cutoff=pending["ended_at"],
                     observed_at=datetime.now(UTC).isoformat())
        self.ok(self.coordinator_route(), RUNNER, {"captain_id": self.captain, "snapshot": final})
        for route in routes:
            self.assertEqual(self.ok(route, RUNNER)["usage_backfill"], [])

    def test_backfill_limits_pending_rows_per_session_and_captain(self):
        session = "capped-backfill"
        self.item, self.execution, self.writer, self.token = self.register(session, runtime="copilot-app")
        self.finish()
        with connect(self.path) as db:
            db.execute("""
                WITH RECURSIVE seq(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM seq WHERE n<101)
                INSERT INTO writers (id, execution_id, item_id, captain_id, runtime, nonce, token_digest,
                                     state, session_id, created_at, confirmed_at, ended_at, end_reason, building)
                SELECT printf('cap-%03d', n), execution_id, item_id, captain_id, runtime,
                       printf('nonce-%03d', n), printf('digest-%03d', n),
                       state, session_id, created_at, confirmed_at, ended_at, end_reason, 0
                FROM writers CROSS JOIN seq WHERE id=?
            """, (self.writer,))
            db.execute("UPDATE writers SET runtime='native-app' WHERE id=?", (self.writer,))
            db.execute("""
                INSERT INTO writer_usage (writer_id, sequence, observed_at, snapshot_json)
                SELECT id, 1, ended_at, json_object('status', 'observed', 'cutoff', ended_at)
                FROM writers WHERE id='cap-000'
            """)
        for route in (f"/v1/session-archives?session_id={session}", f"/v1/captains/{self.captain}"):
            rows = self.ok(route, RUNNER)["usage_backfill"]
            self.assertEqual([row["writer_id"] for row in rows], [f"cap-{n:03}" for n in range(1, 101)])

    def test_rerun_rollup_separates_current_and_all_executions(self):
        credit = {"amount": "1.000000001", "unit": "credits", "basis": "provider_reported", "source": "native UI"}
        snapshot = self.snapshot(credits=credit)
        self.ok("/v1/writer/usage", self.token, snapshot)
        self.finish()
        closed = self.ok(f"/v1/items/{self.item}")["execution"]
        self.ok(f"/v1/items/{self.item}/executions/{self.execution}/rerun", OWNER,
                {"expected_version": closed["version"], "target": "report"})
        _, execution, writer, token = self.register("new-native", self.item)
        current = self.ok("/v1/writer", token)
        newer = dict(snapshot, session_id="new-native", scope="item_exclusive",
                     window_start=current["writer"]["confirmed_at"], cutoff=datetime.now(UTC).isoformat(),
                     observed_at=datetime.now(UTC).isoformat(), credits={**credit, "amount": "2.000000002"})
        self.ok("/v1/writer/usage", token, newer)
        usage = self.detail(execution)["usage"]
        self.assertEqual(usage["execution"]["tokens"]["input"], 10)
        self.assertEqual(usage["item"]["tokens"]["input"], 20)
        self.assertEqual(usage["item"]["covered_sessions"], 2)
        self.assertEqual(usage["item"]["bound_sessions"], 2)
        self.assertEqual(usage["item"]["status"], "pending_final")
        self.assertEqual(usage["item"]["credits"]["amount"], "3.000000003")
        self.assertEqual(usage["item"]["credits_status"], "provisional")
        self.assertIsNone(usage["item"]["tokens"]["total"])

    def test_claude_code_estimate_prices_models_and_explains_gaps(self):
        item, execution, writer, token = self.register("claude-session", runtime="claude-code")
        now = datetime.now(UTC)
        tokens = {"input": 1_000_000, "output": 100_000, "cache_read": 10_000_000, "cache_write": 2_000_000,
                  "reasoning": 50_000, "total": 13_100_000}
        row = {"agent": "main", "model": "claude-opus-5-6", "pricing": "standard", "messages": 3,
               "tokens": tokens, "cache_write_1h": 1_000_000}
        haiku = dict(row, agent="subagent", model="claude-haiku-5-5-20261001")
        sequence = 0

        def estimate(rows, code=200, **fields):
            nonlocal sequence
            sequence += 1
            stamp = (now + timedelta(milliseconds=sequence)).isoformat()
            body = self.snapshot(runtime="claude-code", session_id="claude-session", sequence=sequence,
                                 window_start=now.isoformat(), cutoff=stamp, observed_at=stamp, tokens=tokens,
                                 **({} if rows is None else {"model_usage": rows}), **fields)
            self.ok("/v1/writer/usage", token, body, code=code)
            if code == 200:
                usage = self.detail(execution)["usage"]
                self.assertEqual(usage["execution"]["estimate"], usage["sessions"][0]["estimate"])
                self.assertNotIn("credits", usage["execution"])
                return usage["execution"]["estimate"]

        # An existing record without the new fields still displays.
        self.assertIn("no usage by model", estimate(None)["reason"])
        # 4 input + 2 output + 2 cache read + 5 and 8 for the two cache lifetimes.
        opus = estimate([row], subagents={"included": 0, "missing": 0})
        self.assertEqual((opus["amount"], opus["currency"]), ("21", "USD"))
        self.assertRegex(opus["price_date"], r"^\d{4}-\d\d-\d\d$")
        self.assertTrue(opus["price_source"].startswith("https://platform.claude.com/"))
        self.assertEqual(estimate([row, haiku])["amount"], "21.575")
        self.assertEqual(estimate([row, dict(haiku, pricing="over_100k")])["amount"], "23.875")
        self.assertEqual(estimate([dict(row, pricing="over_100k")])["amount"], "21")
        for change, reason in (({"model": "claude-unknown-9"}, "claude-unknown-9"), ({"model": None}, "name a model"),
                               ({"pricing": "other"}, "non-standard"), ({"cache_write_1h": None}, "lifetime"),
                               ({"tokens": dict(tokens, input=None)}, "token count")):
            with self.subTest(change=change):
                result = estimate([row, dict(row, **change)])
                self.assertNotIn("amount", result)
                self.assertIn(reason, result["reason"])
        # A later message without a reasoning count does not block newer totals.
        tokens = dict(tokens, reasoning=None)
        self.assertEqual(estimate([row])["amount"], "21")
        estimate([dict(row, prompt="private")], code=422)
        estimate([dict(row, cache_write_1h=2_000_001)], code=422)
        estimate([row], code=422, subagents={"included": 1})

        # Other runtimes never gain an estimate.
        self.ok("/v1/writer/usage", self.token, self.snapshot())
        self.assertNotIn("estimate", self.detail()["usage"]["execution"])

    def test_replacement_retains_prior_usage_once_and_revokes_old_transport(self):
        snapshot = self.snapshot(tokens={"input": 9007199254740991})
        self.ok("/v1/writer/usage", self.token, snapshot)
        _, _, writer, token = self.register("replacement-native", self.item, self.writer)
        current = self.ok("/v1/writer", token)
        newer = dict(snapshot, session_id="replacement-native",
                     window_start=current["writer"]["confirmed_at"], cutoff=datetime.now(UTC).isoformat(),
                     observed_at=datetime.now(UTC).isoformat(), tokens={"input": 20})
        self.ok("/v1/writer/usage", token, newer)
        self.ok("/v1/writer/usage", token, newer)
        self.ok("/v1/writer/usage", self.token, snapshot, code=401)
        usage = self.detail()["usage"]
        self.assertEqual(usage["execution"]["tokens"]["input"], "9007199254741011")
        self.assertEqual(usage["execution"]["covered_sessions"], 2)

    def test_shared_lifetime_without_baseline_is_visible_but_excluded(self):
        self.ok("/v1/writer/usage", self.token, self.snapshot(scope="session_lifetime"))
        usage = self.detail()["usage"]
        self.assertIsNone(usage["execution"]["tokens"]["input"])
        self.assertEqual(usage["sessions"][0]["snapshot"]["tokens"]["input"], 10)
        self.assertFalse(usage["sessions"][0]["included"])

    def test_missing_and_reused_native_sessions_are_not_zero_or_summed(self):
        usage = self.detail()["usage"]
        self.assertEqual(usage["execution"]["status"], "unavailable")
        self.assertIsNone(usage["execution"]["tokens"]["input"])
        snapshot = self.snapshot()
        self.ok("/v1/writer/usage", self.token, snapshot)
        self.register("native-writer")
        usage = self.detail()["usage"]
        self.assertIsNone(usage["execution"]["tokens"]["input"])
        self.assertIn("reused", usage["sessions"][0]["reason"])

    def test_quantities_keep_estimates_and_units_without_a_billing_sum(self):
        snapshot = self.snapshot(
            tokens={"input": 10, "output": 0, "total": 99, "reasoning": 3},
            credits={"amount": "1.25", "unit": "provider-a credit", "basis": "estimated", "source": "native UI"},
            money={"amount": "0.01", "unit": "USD", "basis": "estimated", "source": "native UI"})
        self.ok("/v1/writer/usage", self.token, snapshot)
        usage = self.detail()["usage"]
        self.assertEqual(usage["sessions"][0]["snapshot"]["credits"]["basis"], "estimated")
        self.assertEqual(usage["execution"]["tokens"]["total"], 99)
        self.assertEqual(usage["execution"]["tokens"]["reasoning"], 3)
        self.assertEqual(usage["item"]["credits"], snapshot["credits"])
        self.assertEqual(usage["item"]["credits_status"], "provisional")
        self.ok("/v1/writer/usage", self.token, dict(snapshot, sequence=2, credits={
            **snapshot["credits"], "unit": "other credit"}), code=409)

    def test_native_numeric_capture_transports_through_work_and_captain_clients(self):
        snapshot = self.snapshot(tokens={"input": 571954, "output": 3831,
                                         "cache_read": 508365, "cache_write": 63565})
        path = self.path.parent / "numeric-only.json"
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        with patch.object(work_cli, "credential", return_value=(self.url, self.token)), redirect_stdout(StringIO()):
            work_cli.run_work(Namespace(work_command="usage", file=path))
        snapshot["sequence"] = 2
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        config = {"base_url": self.url, "runtime": "native-app"}
        with (patch.object(shift_cli, "load_config", return_value=config),
              patch.object(shift_cli, "load_charter", return_value={}),
              patch.dict("os.environ", PHALANX_RUNNER_TOKEN=RUNNER), redirect_stdout(StringIO())):
            shift_cli.run_shift(Namespace(shift_command="usage", config=path, home=None, captain=self.captain,
                                          item=self.item, execution=self.execution, writer=self.writer, file=path))
        observed = self.detail()["usage"]["execution"]["tokens"]
        self.assertEqual(observed["input"], 571954)
        self.assertEqual(observed["cache_write"], 63565)

    def test_clients_transport_snapshot_without_adding_defaults_or_normalizing_values(self):
        snapshot = self.snapshot(tokens={"input": 10})
        for field in ("model", "credits", "money"):
            del snapshot[field]
        path = self.path.parent / "snapshot.json"
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        with (patch.object(work_cli, "credential", return_value=(self.url, self.token)),
              patch.object(work_cli.APIClient, "call", return_value={}) as api,
              redirect_stdout(StringIO())):
            work_cli.run_work(Namespace(work_command="usage", file=path))
        api.assert_called_once_with("/v1/writer/usage", body=snapshot)
        api = Mock()
        shift_cli._usage_command(api, Namespace(file=path, captain=self.captain,
                                           item=self.item, execution=self.execution, writer=self.writer))
        api.assert_called_once_with(self.coordinator_route(),
                                    body={"captain_id": self.captain, "snapshot": snapshot})

    def test_clients_reject_non_object_usage_files(self):
        path = self.path.parent / "snapshot.json"
        for value in ([], None, "snapshot"):
            path.write_text(json.dumps(value), encoding="utf-8")
            with (self.subTest(value=value),
                  patch.object(work_cli, "credential", return_value=(self.url, self.token)),
                  patch.object(work_cli.APIClient, "call") as api):
                with self.assertRaisesRegex(ValueError, "usage file must hold a JSON object"):
                    work_cli.run_work(Namespace(work_command="usage", file=path))
                with self.assertRaisesRegex(ValueError, "usage file must hold a JSON object"):
                    shift_cli._usage_command(api, Namespace(file=path))
                api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
