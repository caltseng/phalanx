from datetime import UTC, datetime, timedelta
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from phalanx.file_lock import try_file_lock
from phalanx.json_utils import write_json
from phalanx.maintenance import maintenance, maintenance_status, reconcile_maintenance, resource_sample
from phalanx.git import run_git
from phalanx.api_client import APIClient
from phalanx.preview_budget import deadline
from phalanx import shift_cli
from types import SimpleNamespace
from phalanx.shift_archive import cleanup_handoff
from phalanx.workspaces import WorkspaceError


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = {"worktrees": str(Path(temp.name) / "direct")}
        self.receipt = Path(temp.name) / ".direct.phalanx-maintenance.json"
        self.clock = self.enterContext(patch("phalanx.maintenance.datetime", wraps=datetime))
        self.now = datetime(2030, 1, 1, tzinfo=UTC)
        self.clock.now.return_value = self.now
        self.sample = self.enterContext(patch("phalanx.maintenance.resource_sample",
                                            side_effect=lambda: {"state": "unavailable"}))
        def preview(_, checkpoint):
            checkpoint("repo", "next-path")
            return {"selected": []}

        self.reclaim = Mock(side_effect=preview)

    def run_batch(self):
        return maintenance(self.config, self.reclaim)

    def test_wakes_and_successor_share_one_claim_and_skip_when_busy(self):
        self.assertTrue(maintenance_status(self.config)["due"])
        with try_file_lock(self.receipt.with_suffix(".lock")) as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.run_batch()["state"], "skipped")
        self.reclaim.assert_not_called()
        result = self.run_batch()
        self.assertEqual(result["resources"]["state"], "unavailable")
        self.assertFalse(maintenance_status(dict(self.config))["due"])
        self.clock.now.return_value += timedelta(hours=23)
        self.assertEqual(self.run_batch()["state"], "skipped")
        self.clock.now.return_value += timedelta(hours=1)
        self.assertEqual(self.run_batch()["state"], "finished")
        self.assertEqual(self.reclaim.call_count, 2)
        self.assertEqual([call.args[0] for call in self.reclaim.call_args_list], [None, ["repo", "next-path"]])
        self.assertEqual(self.sample.call_count, 2)

    def test_restart_after_apply_claim_requires_exact_reconciliation(self):
        targets = {"old": "a" * 40}
        interrupted = self.now.isoformat()
        write_json(self.receipt, {"state": "running", "started_at": interrupted, "exclusive": targets})
        self.assertEqual(self.run_batch()["state"], "skipped")
        self.clock.now.return_value += timedelta(days=2)
        self.assertEqual(self.run_batch()["uncertain"]["targets"], targets)
        with self.assertRaisesRegex(WorkspaceError, "exact interrupted batch"):
            reconcile_maintenance(self.config, self.clock.now.return_value.isoformat(), "verified")
        reconciled = reconcile_maintenance(self.config, interrupted, "checked exact path and registration")
        self.assertEqual(reconcile_maintenance(self.config, interrupted, "retry"), reconciled)
        self.assertEqual(self.run_batch()["state"], "skipped")
        self.clock.now.return_value += timedelta(days=1)
        self.assertIsNone(self.run_batch()["uncertain"])

    def test_interrupted_preview_keeps_checkpoint_without_an_overlapping_retry(self):
        def interrupted(_, checkpoint):
            checkpoint("repo", "last-claimed-path")
            self.assertEqual(self.run_batch()["state"], "skipped")
            raise KeyboardInterrupt

        self.reclaim.side_effect = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.run_batch()
        self.assertEqual(self.run_batch()["state"], "skipped")
        self.clock.now.return_value += timedelta(days=1)
        self.reclaim.side_effect = None
        self.reclaim.return_value = {"selected": []}
        self.assertEqual(self.run_batch()["state"], "finished")
        self.assertEqual(self.reclaim.call_args.args[0], ["repo", "last-claimed-path"])

    def test_worktree_reclaim_apply_fails_before_loading_config(self):
        with self.assertRaisesRegex(shift_cli.ShiftError, "only through phx shift maintenance"):
            shift_cli.run_shift(SimpleNamespace(shift_command="worktree-reclaim", apply=True))

    def test_due_batch_applies_only_the_exact_pairs_it_previewed(self):
        self.reclaim.side_effect = None
        self.reclaim.return_value = {"selected": [{"item": "done", "head": "a" * 40}]}
        apply = Mock(return_value={"uncertain_removals": {}})
        with patch("phalanx.maintenance.fence.SUPPORTED", True):
            result = maintenance(self.config, self.reclaim, apply)
        apply.assert_called_once_with({"done": "a" * 40})
        self.assertEqual((result["state"], result["exclusive"], result["apply_blocker"]),
                         ("finished", {"done": "a" * 40}, None))

    def test_apply_is_skipped_without_the_fence_on_dry_run_and_after_uncertain_removal(self):
        self.reclaim.side_effect = None
        self.reclaim.return_value = {"selected": [{"item": "done", "head": "a" * 40}]}
        apply = Mock(return_value={"uncertain_removals": {"done": "a" * 40}})
        with patch("phalanx.maintenance.fence.SUPPORTED", False):
            self.assertIn("mandatory exclusive", maintenance(self.config, self.reclaim, apply)["apply_blocker"])
        with patch("phalanx.maintenance.fence.SUPPORTED", True):
            self.clock.now.return_value += timedelta(days=1)
            self.assertEqual(maintenance(self.config, self.reclaim, apply, dry_run=True)["apply_blocker"],
                             "Dry run requested")
            apply.assert_not_called()
            self.clock.now.return_value += timedelta(days=1)
            uncertain = maintenance(self.config, self.reclaim, apply)
            self.assertEqual(uncertain["uncertain"]["targets"], {"done": "a" * 40})
            self.clock.now.return_value += timedelta(days=1)
            held = maintenance(self.config, self.reclaim, apply)
        self.assertEqual(held["apply_blocker"], "An uncertain removal awaits maintenance-reconcile")
        apply.assert_called_once()

    def test_interrupted_apply_holds_later_applies(self):
        self.reclaim.side_effect = None
        self.reclaim.return_value = {"selected": [{"item": "done", "head": "a" * 40}]}
        with patch("phalanx.maintenance.fence.SUPPORTED", True):
            failed = maintenance(self.config, self.reclaim, Mock(side_effect=OSError("interrupted")))
            self.assertEqual((failed["state"], failed["exclusive"]), ("failed", {"done": "a" * 40}))
            self.clock.now.return_value += timedelta(days=1)
            held = maintenance(self.config, self.reclaim, Mock())
        self.assertEqual(held["uncertain"]["targets"], {"done": "a" * 40})
        self.assertIsNotNone(held["apply_blocker"])

    def test_expired_preview_retains_completed_checks_without_applying(self):
        def partial(_, checkpoint):
            checkpoint("repo", "next-path")
            deadline.set(float("-inf"))
            return {"selected": [{"item": "done", "head": "a" * 40}]}

        self.reclaim.side_effect = partial
        apply = Mock()
        with patch("phalanx.maintenance.fence.SUPPORTED", True):
            batch = maintenance(self.config, self.reclaim, apply)
        apply.assert_not_called()
        self.assertEqual(batch["state"], "failed")
        self.assertIn("exceeded its time budget", batch["apply_blocker"])
        self.assertEqual(batch["worktrees"]["selected"][0]["item"], "done")

    def test_preview_timeout_is_persisted_without_retry(self):
        def expired(_, checkpoint):
            checkpoint("repo", "next-path")
            deadline.set(float("-inf"))
            return run_git(Path.cwd(), "--version")

        self.reclaim.side_effect = expired
        with patch("phalanx.git.subprocess.Popen") as popen:
            batch = self.run_batch()
        self.assertIn("exceeded its time budget", batch["reason"])
        self.assertEqual(batch["preview_cursor"], ["repo", "next-path"])
        popen.assert_not_called()
        self.assertIsNone(deadline.get())
        self.assertEqual(self.run_batch()["state"], "skipped")
        self.reclaim.assert_called_once()

    def test_counter_failure_skips_resource_actions(self):
        self.sample.side_effect = resource_sample
        with patch("phalanx.maintenance._command", side_effect=subprocess.TimeoutExpired("counters", 10)):
            batch = self.run_batch()
        self.assertEqual(batch["resources"]["reason"], "TimeoutExpired")
        self.assertEqual(batch["resources"]["action"], "skip resource cleanup")
        self.assertEqual(batch["state"], "finished")

    def test_api_preview_stops_reading_when_stream_exhausts_budget(self):
        api = APIClient("http://127.0.0.1:8000", "test-token")
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        api.opener = Mock()
        api.opener.open.return_value = response
        response.read1.side_effect = lambda _: (deadline.set(float("-inf")), b'{"partial":')[1]
        self.reclaim.side_effect = lambda *_: api.call("/v1/repositories")
        self.assertIn("exceeded its time budget", self.run_batch()["reason"])
        response.read1.assert_called_once()
        response.__exit__.assert_called_once()


class CleanupHandoffTests(unittest.TestCase):
    def test_cli_inspects_lineage_without_attributing_captain_activity(self):
        args = SimpleNamespace(shift_command="cleanup-handoff", config="test.json", home=None,
                               captain="queried-captain")
        base = "http://127.0.0.1:8000"
        with patch.dict("os.environ", {"PHALANX_RUNNER_TOKEN": "test-token"}), \
                patch.object(shift_cli, "load_config", return_value={"base_url": base}), \
                patch.object(shift_cli, "load_charter"), patch.object(shift_cli, "APIClient") as client, \
                patch.object(shift_cli, "print_json"):
            client.return_value.call.return_value = {"id": args.captain, "parent_id": None}
            shift_cli.run_shift(args)
        client.assert_called_once_with(base, "test-token", captain_id=None, captain_session=None)
        client.return_value.call.assert_called_once_with("/v1/captains/queried-captain")

    def test_successive_captains_can_find_unresolved_creator_without_inheriting_authority(self):
        binding = {"session_id": "writer-native", "execution_id": "execution", "id": "writer",
                   "item_id": "item", "archive_outcome": "blocked", "archive_reason": "no native transfer"}
        records = {
            "current": {"id": "current", "parent_id": "middle"},
            "middle": {"id": "middle", "parent_id": "origin", "state": "ended", "cleanup_pending": 0},
            "origin": {"id": "origin", "parent_id": None, "state": "ended", "cleanup_pending": 1,
                       "session_ref": "creator", "ended_writers": [binding]},
        }
        def api(route):
            return records[route.rsplit("/", 1)[1]]

        first = cleanup_handoff(api, "current")
        held, = first["predecessor_cleanup"]
        self.assertEqual((held["creator_session"], held["ended_writers"]), ("creator", [binding]))
        self.assertEqual(held["state"], "native_authority_required")
        self.assertIn("delegated exact-session archive capability", held["reason"])
        self.assertEqual(cleanup_handoff(api, "current"), first)
        records["origin"]["cleanup_pending"] = 0
        self.assertEqual(cleanup_handoff(api, "current")["predecessor_cleanup"], [])
