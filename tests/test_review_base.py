import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fixtures import git
from phalanx.review_base import verify_base_advance, verify_integration_base


class ReviewBaseTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.repo, "init", "-b", "main")
        self.base = self.commit("shared.txt", "base")
        git(self.repo, "switch", "-c", "candidate")

    def commit(self, name, contents):
        file = self.repo / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(contents, encoding="utf-8")
        git(self.repo, "add", "--", name)
        git(self.repo, "commit", "-m", f"Change {name}")
        return git(self.repo, "rev-parse", "HEAD")

    def test_unrelated_advance_preserves_the_pinned_comparison(self):
        head = self.commit("shared.txt", "candidate")
        git(self.repo, "switch", "main")
        tip = self.commit("unrelated file.txt", "main")
        verify_base_advance(self.repo, self.base, tip, head)

    def test_disjoint_advance_can_break_a_new_caller(self):
        git(self.repo, "switch", "main")
        original = self.commit("lib.py", "def greet(): return 'hello'\n")
        git(self.repo, "switch", "candidate")
        git(self.repo, "merge", "--ff-only", original)
        head = self.commit("app.py", "from lib import greet\nprint(greet())\n")
        app = [sys.executable, "-B", "app.py"]
        subprocess.run(app, cwd=self.repo, capture_output=True, check=True)
        verify_integration_base(self.repo, original, head)

        git(self.repo, "switch", "main")
        tip = self.commit("lib.py", "def hello(): return 'hello'\n")
        verify_base_advance(self.repo, original, tip, head)
        with self.assertRaisesRegex(ValueError, "does not include the live base"):
            verify_integration_base(self.repo, tip, head)

        git(self.repo, "switch", "candidate")
        git(self.repo, "merge", "--no-edit", tip)
        result = subprocess.run(app, cwd=self.repo, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ImportError", result.stderr)

    def test_second_advance_invalidates_the_checked_refresh(self):
        head = self.commit("shared.txt", "candidate")
        git(self.repo, "switch", "main")
        first_tip = self.commit("unrelated.txt", "first")
        second_tip = self.commit("unrelated.txt", "second")
        git(self.repo, "switch", "candidate")
        git(self.repo, "merge", "--no-edit", first_tip)
        checked_head = git(self.repo, "rev-parse", "HEAD")
        verify_base_advance(self.repo, self.base, second_tip, head)

        env = {
            **os.environ,
            "PATH": str(Path(shutil.which("git")).parent),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        }
        command = [sys.executable, "-m", "phalanx", "work", "verify-integration-base"]
        result = subprocess.run([*command, first_tip, checked_head], cwd=self.repo, env=env,
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), {"includes_live_base": True})
        result = subprocess.run([*command, second_tip, checked_head], cwd=self.repo, env=env,
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not include the live base", result.stderr)

    def test_configured_client_compares_without_writer_credentials(self):
        head = self.commit("shared.txt", "candidate")
        git(self.repo, "switch", "main")
        tip = self.commit("unrelated.txt", "main")
        overlapping = self.commit("shared.txt", "main")
        env = {
            **os.environ,
            "PATH": str(Path(shutil.which("git")).parent),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        }
        command = [sys.executable, "-m", "phalanx", "work", "compare-base", self.base]
        result = subprocess.run([*command, tip, head], cwd=self.repo, env=env,
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), {"disjoint": True})
        result = subprocess.run([*command, overlapping, head], cwd=self.repo, env=env,
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("touches PR paths", result.stderr)

    def test_overlapping_edit_requires_revalidation_even_after_revert(self):
        head = self.commit("shared.txt", "candidate")
        git(self.repo, "switch", "main")
        overlapping = self.commit("shared.txt", "main")
        reverted = self.commit("shared.txt", "base")
        for tip in (overlapping, reverted):
            with self.subTest(tip=tip), self.assertRaisesRegex(ValueError, "touches PR paths"):
                verify_base_advance(self.repo, self.base, tip, head)

    def test_rename_source_and_directory_file_conflict_are_not_disjoint(self):
        self.commit("shared.txt", "candidate")
        head = self.commit("new-dir/subdir/file.txt", "candidate")
        git(self.repo, "switch", "main")
        git(self.repo, "mv", "shared.txt", "renamed.txt")
        git(self.repo, "commit", "-m", "Rename shared file")
        rename_tip = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "touches PR paths"):
            verify_base_advance(self.repo, self.base, rename_tip, head)
        git(self.repo, "switch", "-c", "directory-conflict", self.base)
        dir_tip = self.commit("new-dir", "base file")
        with self.assertRaisesRegex(ValueError, "touches PR paths"):
            verify_base_advance(self.repo, self.base, dir_tip, head)

    def test_changed_merge_base_or_rewrite_requires_revalidation(self):
        head = self.commit("shared.txt", "candidate")
        git(self.repo, "switch", "main")
        tip = self.commit("unrelated.txt", "advance")
        with self.assertRaisesRegex(ValueError, "base was rewritten"):
            verify_base_advance(self.repo, tip, self.base, head)
        git(self.repo, "merge", "--no-edit", "candidate")
        merged_tip = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "merge base changed"):
            verify_base_advance(self.repo, tip, merged_tip, head)
