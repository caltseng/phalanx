from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from phalanx import shift
from phalanx.charter import ShiftError, load_charter

from fixtures import git
from shift_fixtures import CHARTER, DELEGATION


class CharterTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        git(self.checkout, "init", "-q")
        (self.root / "charter").mkdir()
        self.config = {"base_url": "http://127.0.0.1:1", "runtime": "any-runtime",
                       "worktrees": str(self.root / "worktrees"), "charter": str(self.root / "charter" / "c.toml"),
                       "repositories": {"repo": {"checkout": str(self.checkout), "base_branch": "main"}}}

    def charter(self, text, path=None):
        path = Path(path or self.config["charter"])
        path.write_text(text, encoding="utf-8")
        return load_charter(dict(self.config, charter=str(path)))

    def test_charter_is_validated_and_revisioned(self):
        charter = self.charter(CHARTER + "[shift]\nmax_hours = 2\n")
        self.assertEqual(charter["revision"], hashlib.sha256(Path(self.config["charter"]).read_bytes()).hexdigest())
        self.assertEqual(charter["shift"], {"max_hours": 2})
        for text in (CHARTER + 'extra = "x"\n', CHARTER.replace('["the owner ends the run"]', "[]"),
                     CHARTER + "[shift]\nmax_hours = 0\n",
                     CHARTER + "[shift]\nmax_hours = true\n", "goal = [\n"):
            with self.subTest(text=text), self.assertRaises(ShiftError):
                self.charter(text)
        self.assertEqual(self.charter(CHARTER.replace('["repo"]', '["repo", "other"]'))["repositories"],
                         ["repo", "other"])
        without_scope = CHARTER.replace('repositories = ["repo"]\n', "")
        self.assertEqual(self.charter(without_scope)["repositories"], [])
        with self.assertRaisesRegex(ShiftError, "delegation repositories must be inside the charter"):
            self.charter(without_scope + DELEGATION)

    def test_charter_rejects_unsupported_shift_settings(self):
        for field in ("max_writers", "max_building_writers", "max_wakes", "max_compactions", "unknown"):
            for value in ("5", "0", "true", '"4"'):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(
                        ShiftError,
                        r"Charter \[shift\] takes a positive integer max_hours"):
                    self.charter(CHARTER + f"[shift]\n{field} = {value}\n")

    def test_intake_delegation_is_explicit_scoped_and_revisioned(self):
        delegated = self.charter(CHARTER + DELEGATION)
        self.assertNotEqual(delegated["revision"], self.charter(CHARTER)["revision"])
        for text in (
            DELEGATION.replace('["repo"]', '["other"]'),
            DELEGATION.replace('["checked_in", "report"]', '["anything"]'),
            DELEGATION.replace('["ready"]', '["anything"]'),
            DELEGATION.replace('["main"]', '[]'),
            DELEGATION.replace('session_ref = "coordinator-session"', 'session_ref = ""'),
            DELEGATION.replace('scope = "Queue requested implementation work; no service, trust or credential changes"\n', ''),
            DELEGATION + 'trusted = true\n',
            DELEGATION + DELEGATION,
        ):
            with self.subTest(text=text), self.assertRaises(ShiftError):
                self.charter(CHARTER + text)
        source = "11111111-2222-3333-4444-555555555555"
        self.config["runtime"] = "copilot-app"
        bare = DELEGATION.replace("coordinator-session", source)
        qualified = DELEGATION.replace("coordinator-session", f"ghapp://sessions/{source}")
        with self.assertRaisesRegex(ShiftError, "unique"):
            self.charter(CHARTER + bare + qualified)

    def test_review_projection_refuses_missing_or_stale_charter_revision_before_reserving(self):
        charter = self.charter(CHARTER)
        api = mock.Mock()
        for revision in (None, "superseded"):
            with self.subTest(revision=revision), self.assertRaises(ShiftError):
                shift.launch(api, self.config, charter, "captain", "item",
                             independent_final_head_review=True, charter_revision=revision)
        api.assert_not_called()

    def test_rotation_is_due_at_24_elapsed_hours_regardless_of_counts_or_queue_stop_prose(self):
        charter = self.charter(CHARTER)
        old_charter = self.charter(CHARTER.replace("the owner ends the run", "the queue is empty"))
        now = datetime.now(UTC)
        captain = {"created_at": now.isoformat(), "wake_count": 0}
        for policy in (charter, old_charter):
            for count in (None, 0, 5, 100):
                for wakes in (0, 48, 1000):
                    for seconds in (21 * 60, 4 * 3600, 24 * 3600 - 1, 24 * 3600, 24 * 3600 + 1):
                        with self.subTest(count=count, wakes=wakes, seconds=seconds, policy=policy["stop_when"]):
                            current = dict(captain, wake_count=wakes, compaction_count=count)
                            bounds = shift.shift_bounds(current, policy, now + timedelta(seconds=seconds))
                            self.assertEqual(bounds["compaction_count"], count)
                            self.assertEqual(bounds["wakes"], wakes)
                            self.assertEqual(bounds["handoff_due"],
                                             ["shift age reached 24 h"] if seconds >= 24 * 3600 else [])
        self.assertIsNone(shift.shift_bounds(captain, charter, now)["compaction_count"])

    def test_charter_must_live_outside_checkouts_and_worktrees(self):
        for path in (self.checkout / "c.toml", self.root / "worktrees" / "c.toml"):
            path.parent.mkdir(exist_ok=True)
            with self.subTest(path=path), self.assertRaisesRegex(ShiftError, "outside every checkout"):
                self.charter(CHARTER, path)


if __name__ == "__main__":
    unittest.main()
