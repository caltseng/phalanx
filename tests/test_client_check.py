import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from unittest import mock

from phalanx import client_check, shift_cli
from phalanx.work_cli import client_info


class ClientCheckTest(unittest.TestCase):
    def setUp(self):
        client_check._probe.cache_clear()
        self.addCleanup(client_check._probe.cache_clear)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def work_command(self, report=None, exit_code=0):
        """A stand-in launcher: `<command> client` prints `report` and exits with `exit_code`."""
        script = self.root / f"launcher{len(list(self.root.iterdir()))}.py"
        script.write_text(f"import json, sys\nassert sys.argv[1:] == ['client']\n"
                          f"print(json.dumps({report!r}))\nsys.exit({exit_code})\n", encoding="utf-8")
        return f'"{sys.executable}" "{script}"'

    def test_work_client_reports_this_package_and_every_kickoff_reference(self):
        info = client_info()
        self.assertEqual(info["phalanx"], client_check.active_client())
        references = client_check.kickoff_references()
        self.assertIn("check-failure", references["work_commands"])
        self.assertIn("flaky-tests", references["prompts"])
        self.assertLessEqual(set(references["work_commands"]), set(info["work_commands"]))
        self.assertLessEqual(set(references["prompts"]), set(info["prompts"]))

    def test_work_command_on_the_active_client_passes(self):
        command = self.work_command(client_info())
        result = client_check.client_check({"work_command": command, "worktrees": str(self.root)})
        self.assertTrue(result["ok"], result)
        self.assertIsNone(client_check.client_mismatch({"work_command": command}))

    def test_partial_adoption_is_flagged(self):
        stale = {**client_info(), "phalanx": str(self.root / "old-snapshot" / "phalanx")}
        missing = {**client_info(), "work_commands": ["status"], "prompts": ["captain"]}
        cases = {
            "other snapshot": (self.work_command(stale), "not the active client"),
            "missing kickoff commands": (self.work_command(missing), "work check-failure"),
            "predates client report": (self.work_command(exit_code=2), "failed (exit 2"),
            "not a report": (self.work_command("not json"), "not the client report"),
        }
        for name, (command, reason) in cases.items():
            with self.subTest(name):
                mismatch = client_check.client_mismatch({"work_command": command})
                self.assertEqual(mismatch["kind"], "client_snapshot_mismatch")
                self.assertIn(reason, mismatch["reason"])
                self.assertEqual(mismatch["work_command"], command)
        self.assertIn("shift prompt flaky-tests",
                      client_check.client_mismatch({"work_command": cases["missing kickoff commands"][0]})["reason"])

    def test_probe_ignores_the_captain_wrappers_pythonpath(self):
        script = self.root / "pythonpath_launcher.py"
        active = client_info()
        stale = {**active, "phalanx": str(self.root / "installed" / "phalanx")}
        script.write_text(f"import json, os\nprint(json.dumps({active!r} if os.environ.get('PYTHONPATH') else {stale!r}))\n",
                          encoding="utf-8")
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(Path(active["phalanx"]).parent)}):
            mismatch = client_check.client_mismatch({"work_command": f'"{sys.executable}" "{script}"'})
        self.assertIn("not the active client", mismatch["reason"])

    def run_shift(self, command, work_command):
        config = {"work_command": work_command, "base_url": "http://127.0.0.1:1", "runtime": "codex"}
        args = Namespace(shift_command=command, config=self.root / "shift.json", home=None,
                         captain="captain", as_captain=None, fill=False, replaces=None, item="item",
                         independent_final_head_review=False, charter_revision=None)
        output = io.StringIO()
        with mock.patch.object(shift_cli, "load_config", return_value=config), \
                mock.patch.object(shift_cli, "load_charter", return_value={"revision": "r"}), \
                mock.patch.object(shift_cli.shift, "status", return_value={"flags": []}), \
                mock.patch.object(shift_cli.shift, "launch", return_value={"kickoff": "..."}), \
                mock.patch.dict(os.environ, {"PHALANX_RUNNER_TOKEN": "token"}), redirect_stdout(output):
            shift_cli.run_shift(args)
        return json.loads(output.getvalue())

    def test_launch_status_and_client_check_surface_a_mismatch(self):
        stale = self.work_command({**client_info(), "phalanx": str(self.root / "old" / "phalanx")})
        current = self.work_command(client_info())
        for command in ("launch", "status"):
            with self.subTest(command):
                self.assertEqual(self.run_shift(command, stale)["client_mismatch"]["kind"], "client_snapshot_mismatch")
                self.assertNotIn("client_mismatch", self.run_shift(command, current))
        with self.assertRaises(SystemExit) as failed, redirect_stdout(io.StringIO()):
            self.run_shift("client-check", stale)
        self.assertEqual(failed.exception.code, 1)
        self.assertTrue(self.run_shift("client-check", current)["ok"])


if __name__ == "__main__":
    unittest.main()
