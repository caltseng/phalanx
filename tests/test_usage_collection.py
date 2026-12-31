from datetime import UTC, datetime, timedelta
from functools import partial
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from phalanx import shift, shift_cli, usage_collection, work_cli
from phalanx.__main__ import build_parser


START = "2026-12-12T10:00:00.020000Z"
CREATED = "2026-12-12T10:00:00.025Z"
END = "2026-12-12T10:05:00.010000Z"
SESSION = "bound-native-session"


class NativeUsageTest(unittest.TestCase):
    def setUp(self):
        self.row = {
            "writer_id": "writer", "execution_id": "execution", "session_id": SESSION,
            "runtime": "codex", "created_at": START, "ended_at": END, "unique_binding": True,
            "status": "unavailable", "snapshot": None, "acquisition_error": None,
        }
        self.detail = {
            "item": {"item_id": "item", "status": "completed"},
            "usage": {"sessions": [self.row]},
        }
        self.api = Mock(side_effect=[self.detail, {"accepted": True}])
        self.args = build_parser().parse_args([
            "shift", "usage", "--item", "item", "--execution", "execution",
            "--writer", "writer", "--captain", "captain", "--native",
        ])
        self.codex_metadata = {"thread": {"id": SESSION, "createdAt": 1797069600, "updatedAt": 1797069898,
                                          "status": {"type": "notLoaded"}, "path": "local history"}}
        self.codex_history = {"data": [{"status": "completed", "completedAt": 1797069898, "items": []}]}
        self.codex_usage = {"summary": {"lifetimeTokens": 9999999}, "threadUsage": {
            "threadId": SESSION, "estimatedUsageCreditsMicros": 1250000,
            "groups": [{"inputTokens": 30, "outputTokens": 4, "cachedInputTokens": 2, "totalTokens": 34},
                       {"inputTokens": 20, "outputTokens": 0, "totalTokens": 20}],
        }}

    def test_codex_requests_exact_thread_and_publishes_attributed_estimate(self):
        config = {"runtime": "codex", "codex_app_server": ["custom-codex", "app-server"]}
        with patch.object(usage_collection, "codex_read",
                          return_value=([self.codex_usage, self.codex_metadata, self.codex_history], "codex-cli 0.177.4")) as native:
            self.assertTrue(shift_cli._usage_command(self.api, self.args, config)["accepted"])
        native.assert_called_once_with([
            ("account/usage/read", {"threadId": SESSION}), ("thread/read", {"threadId": SESSION}),
            ("thread/turns/list", {"threadId": SESSION, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"}),
        ], command=config["codex_app_server"])
        route = self.api.call_args.args[0]
        self.assertEqual(route, "/v1/items/item/executions/execution/writers/writer/usage")
        snapshot = self.api.call_args.kwargs["body"]["snapshot"]
        self.assertEqual(snapshot["session_id"], SESSION)
        self.assertEqual(snapshot["tokens"], {"input": 50, "output": 4, "total": 54})
        self.assertEqual((snapshot["credits"]["amount"], snapshot["credits"]["basis"]), ("1.25", "estimated"))
        self.assertEqual((snapshot["status"], snapshot["cutoff"]), ("observed", END))
        self.assertNotIn("lifetimeTokens", str(snapshot))
        self.assertNotIn("local history", str(snapshot))

    def test_codex_ignores_counters_above_safe_integer_bound(self):
        started = datetime.fromisoformat(START.replace("Z", "+00:00"))
        cutoff = datetime.fromisoformat(END.replace("Z", "+00:00"))
        result = {"threadUsage": {"threadId": SESSION, "groups": [
            {"inputTokens": 2**53, "outputTokens": 0},
        ]}}
        with patch.object(usage_collection, "codex_read",
                          return_value=([result, self.codex_metadata, self.codex_history], "fixture")):
            tokens, credits, _, _ = usage_collection._codex(SESSION, started, cutoff, command=None)
        self.assertEqual(tokens, {"output": 0})
        self.assertIsNone(credits)

    def test_codex_can_report_credits_without_token_breakdown(self):
        result = {"threadUsage": {"threadId": SESSION, "estimatedUsageCreditsMicros": 0, "groups": []}}
        with patch.object(usage_collection, "codex_read",
                          return_value=([result, self.codex_metadata, self.codex_history], "fixture")):
            shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})
        snapshot = self.api.call_args.kwargs["body"]["snapshot"]
        self.assertEqual((snapshot["status"], snapshot["tokens"], snapshot["credits"]["amount"]),
                         ("observed", {}, "0"))

    def test_wake_collects_exact_thread_through_cancelled_writers_end(self):
        self.detail["item"]["status"] = "cancelled"
        captain = {"id": "captain", "usage_backfill": [
            {"runtime": "copilot-app", "writer_id": "other"},
            {"runtime": "codex", "item_id": "item", "execution_id": "execution", "writer_id": "writer"},
        ]}
        with patch.object(usage_collection, "codex_read",
                          return_value=([self.codex_usage, self.codex_metadata, self.codex_history], "fixture")):
            result = usage_collection.backfill_on_wake(self.api, captain, {"runtime": "codex"})
        self.assertEqual(result, {"writer_id": "writer", "accepted": True})
        snapshot = self.api.call_args.kwargs["body"]["snapshot"]
        self.assertEqual((snapshot["cutoff"], snapshot["status"]), (END, "observed"))

    def test_wake_records_native_source_unavailable_through_ownership_end(self):
        captain = {"id": "captain", "usage_backfill": [
            {"runtime": "codex", "item_id": "item", "execution_id": "execution", "writer_id": "writer"},
        ]}
        with patch.object(usage_collection, "codex_read", side_effect=TimeoutError):
            usage_collection.backfill_on_wake(self.api, captain, {"runtime": "codex"})
        snapshot = self.api.call_args.kwargs["body"]["snapshot"]
        self.assertEqual((snapshot["cutoff"], snapshot["status"]), (END, "unavailable"))
        self.assertIn("could not read usage for the bound thread", snapshot["reason"])

    def test_registered_source_is_used_by_both_clis_without_runtime_flags(self):
        runtime = "test-runtime"
        self.row["runtime"] = runtime
        read = Mock(side_effect=lambda session, started, window, ended, path: (
            {"input": 7, "output": 3}, None, "fixture", "bounded usage", ended or CREATED
        ))
        source = usage_collection.UsageSource("test-provider", "local", "test-source",
                                              partial(usage_collection._window_snapshot, read=read))
        writer_api = Mock(side_effect=[{"writer": dict(self.row, ended_at=None)}, {"accepted": True}])
        work = build_parser().parse_args(["work", "usage", "--native"])
        with (patch.dict(usage_collection.SOURCES, {runtime: source}),
              patch.object(work_cli, "credential", return_value=("https://example.test", "fixture")),
              patch.object(work_cli, "guarded", return_value=writer_api),
              patch.object(work_cli, "print_json")):
            work_cli.run_work(work)
            self.assertTrue(shift_cli._usage_command(self.api, self.args, {"runtime": runtime})["accepted"])
        active = writer_api.call_args.kwargs["body"]
        final = self.api.call_args.kwargs["body"]["snapshot"]
        self.assertEqual((active["runtime"], active["provider"], active["source"], active["status"]),
                         (runtime, "test-provider", "test-source", "pending_final"))
        self.assertEqual((final["session_id"], final["tokens"], final["cutoff"], final["status"]),
                         (SESSION, {"input": 7, "output": 3}, END, "observed"))

    def test_unsupported_runtime_is_named_without_collecting_or_posting_usage(self):
        runtime = "unknown-runtime"
        with self.assertRaisesRegex(ValueError, runtime):
            shift_cli._usage_command(self.api, self.args, {"runtime": runtime})
        self.api.assert_not_called()
        self.row["runtime"] = runtime
        with self.assertRaisesRegex(ValueError, f"{runtime}.*codex"):
            shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})
        self.api.assert_called_once_with("/v1/operator/executions/execution/timeline?limit=1")
        writer_api = Mock(return_value={"writer": dict(self.row, runtime=runtime, ended_at=None)})
        with self.assertRaisesRegex(ValueError, runtime):
            usage_collection.active_snapshot(writer_api)
        writer_api.assert_called_once_with("/v1/writer")

    def test_native_row_is_required_only_by_its_registered_source(self):
        self.row["runtime"] = "copilot-app"
        with self.assertRaisesRegex(ValueError, "copilot-app.*--native ROW.json"):
            shift_cli._usage_command(self.api, self.args, {"runtime": "copilot-app"})
        self.row["runtime"] = "codex"
        self.args.native = "unexpected.json"
        self.api.side_effect = [self.detail]
        with self.assertRaisesRegex(ValueError, "codex.*does not take a usage row"):
            shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})

    def test_codex_null_or_wrong_thread_never_publishes_account_usage(self):
        for thread in (None, {**self.codex_usage["threadUsage"], "threadId": "elsewhere"}):
            with self.subTest(provider=thread):
                self.api.side_effect = [self.detail, {"accepted": True}]
                result = {**self.codex_usage, "threadUsage": thread}
                with patch.object(usage_collection, "codex_read",
                                  return_value=([result, self.codex_metadata, self.codex_history], "codex-cli 0.177.4")):
                    shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})
                snapshot = self.api.call_args.kwargs["body"]["snapshot"]
                self.assertEqual((snapshot["status"], snapshot["tokens"], snapshot["credits"]),
                                 ("unavailable", {}, None))

    def test_codex_refuses_lifetime_totals_after_closure_or_with_uncertain_activity(self):
        for changed in ({"updatedAt": 1797069910}, {"updatedAt": 1797069900}, {"updatedAt": None},
                        {"status": {"type": "active"}}):
            with self.subTest(changed=changed):
                self.api.side_effect = [self.detail, {"accepted": True}]
                metadata = {"thread": {**self.codex_metadata["thread"], **changed}}
                with patch.object(usage_collection, "codex_read",
                                  return_value=([self.codex_usage, metadata, self.codex_history], "codex-cli 0.177.4")):
                    shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})
                snapshot = self.api.call_args.kwargs["body"]["snapshot"]
                self.assertEqual((snapshot["status"], snapshot["tokens"], snapshot["credits"]),
                                 ("unavailable", {}, None))
                self.assertIn("bounded", snapshot["reason"])

    def test_codex_ready_metadata_cannot_mask_an_in_progress_latest_turn(self):
        history = {"data": [{"status": "inProgress", "completedAt": None, "items": []}]}
        with patch.object(usage_collection, "codex_read",
                          return_value=([self.codex_usage, self.codex_metadata, history], "codex-cli 0.177.4")):
            shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})
        snapshot = self.api.call_args.kwargs["body"]["snapshot"]
        self.assertEqual((snapshot["status"], snapshot["credits"]), ("unavailable", None))

    def test_reused_or_multiple_bindings_never_query_the_provider(self):
        for sessions in ([dict(self.row, unique_binding=False)], [self.row, self.row]):
            with self.subTest(sessions=sessions):
                self.detail["usage"]["sessions"] = sessions
                self.api.side_effect = [self.detail]
                with patch.object(usage_collection, "codex_read") as native:
                    with self.assertRaisesRegex(ValueError, "unique session|one writer"):
                        shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})
                    native.assert_not_called()

    def test_already_observed_is_no_op_and_unavailable_can_retry(self):
        self.row["snapshot"] = {"source": "account/usage/read", "origin": "app-server", "account": "local",
                                "scope": "item_exclusive", "sequence": 3, "cutoff": self.row["ended_at"]}
        self.row["status"] = "observed"
        with patch.object(usage_collection, "codex_read") as native:
            result = shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})
            self.assertFalse(result["accepted"])
            native.assert_not_called()
        self.row["acquisition_error"] = dict(self.row["snapshot"], sequence=4)
        self.row["status"] = "partial"
        self.api.side_effect = [self.detail, {"accepted": True}]
        with patch.object(usage_collection, "codex_read",
                          return_value=([self.codex_usage, self.codex_metadata, self.codex_history], "codex-cli 0.177.4")):
            shift_cli._usage_command(self.api, self.args, {"runtime": "codex"})
        self.assertEqual(self.api.call_args.kwargs["body"]["snapshot"]["sequence"], 5)

    def test_copilot_prompt_query_only_counts_the_verified_window_and_leaves_credits_unknown(self):
        now = datetime.now(UTC).replace(microsecond=0)
        date_before = (now - timedelta(seconds=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        inside = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        last = (now + timedelta(seconds=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        end = (now + timedelta(seconds=1, microseconds=600)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        after = (now + timedelta(seconds=1, milliseconds=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        worker = shift.prompt("worker")
        cleanup = shift.prompt("cleanup")
        query = shift.prompt("copilot-usage-query").split("```sql\n", 1)[1].split("\n```", 1)[0]
        self.assertIn("usage --native <row.json>", worker)
        self.assertIn("--unavailable", cleanup)
        window = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
        query = query.replace("<cutoff>", end).replace("<session-id>", SESSION).replace("<window-start>", window)
        with sqlite3.connect(":memory:") as db, TemporaryDirectory() as directory:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE sessions(id TEXT, created_at TEXT);
                CREATE TABLE assistant_usage_events(session_id TEXT, created_at TEXT, input_tokens INTEGER,
                    output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
                    reasoning_tokens INTEGER, total_nano_aiu INTEGER);
            """)
            db.execute("INSERT INTO sessions VALUES(?,?)", (SESSION, inside))
            db.executemany("INSERT INTO assistant_usage_events VALUES(?,?,?,?,?,?,?,?)", [
                (SESSION, inside, 30, 5, 2, 0, 1, 1000000000),
                (SESSION, inside, 20, 0, None, 0, 0, 250000000),
                (SESSION, last, 1, 2, 3, 4, 5, 1000000000),
                (SESSION, after, 1000, 1000, 1000, 1000, 1000, 1000000000),
                ("different", inside, 1000, 1000, 1000, 1000, 1000, 1000000000),
            ])
            self.row.update(runtime="copilot-app", created_at=date_before, ended_at=end,
                            snapshot={"provider": "github-copilot", "origin": "app-local-history",
                                      "source": "app_session_metadata", "account": "original-account",
                                      "epoch": "session-created", "model": None, "scope": "item_exclusive",
                                      "sequence": 4, "window_start": inside, "observed_at": inside})
            file = Path(directory) / "copilot.json"
            self.args.native = file
            result = dict(db.execute(query).fetchone(), source_version="fixture app build")
            file.write_text(json.dumps(result), encoding="utf-8")
            shift_cli._usage_command(self.api, self.args, {"runtime": "copilot-app", "account": "original-account"})
            snapshot = self.api.call_args.kwargs["body"]["snapshot"]
            self.assertEqual(snapshot["tokens"], {
                "input": 51, "output": 7, "cache_read": None, "cache_write": 4, "reasoning": 6,
            })
            self.assertEqual((snapshot["sequence"], snapshot["window_start"], snapshot["account"]),
                             (5, inside, "original-account"))
            self.assertEqual(snapshot["credits"], {
                "amount": "2.25", "unit": "GitHub AI credits", "basis": "provider_reported",
                "source": "Copilot assistant_usage_events.total_nano_aiu",
            })
            db.execute("UPDATE assistant_usage_events SET total_nano_aiu=NULL WHERE created_at=?", (last,))
            partial = db.execute(query).fetchone()
            self.assertEqual(partial["credit_events"], 2)
            self.assertIsNone(partial["total_nano_aiu"])
            file.write_text(json.dumps({**result, "credit_events": 2, "total_nano_aiu": 1_250_000_000}),
                            encoding="utf-8")
            self.api.side_effect = [self.detail, {"accepted": True}]
            shift_cli._usage_command(self.api, self.args, {"runtime": "copilot-app", "account": "original-account"})
            self.assertIsNone(self.api.call_args.kwargs["body"]["snapshot"]["credits"])

    def test_copilot_mismatched_session_or_cutoff_is_refused(self):
        self.row["runtime"] = "copilot-app"
        with TemporaryDirectory() as directory:
            file = Path(directory) / "copilot.json"
            self.args.native = file
            for fields, message in (({"session_id": "wrong"}, "confirmed session"), ({"cutoff": CREATED}, "cutoff")):
                with self.subTest(fields=fields):
                    result = dict(dict(session_id=SESSION, session_created_at=CREATED, cutoff=END,
                                       source_version="fixture app build"), **fields)
                    file.write_text(json.dumps(result), encoding="utf-8")
                    self.api.side_effect = [self.detail]
                    with self.assertRaisesRegex(ValueError, message):
                        shift_cli._usage_command(self.api, self.args, {"runtime": "copilot-app"})
