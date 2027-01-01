import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from phalanx import claude_readiness
from phalanx.api_client import APIClient
from phalanx.charter import load_charter

from fixtures import OWNER, RUNNER, SharedServerFixture, git, run_cli


CHARTER = """goal = "Deliver the pilot's queued work"
repositories = ["repo"]
allowed_actions = ["launch and replace writer sessions"]
escalate = ["anything outside the goal"]
stop_when = ["the owner ends the run"]
"""

DELEGATION = """
[[intake_delegations]]
session_ref = "coordinator-session"
scope = "Queue requested implementation work; no service, trust or credential changes"
repositories = ["repo"]
targets = ["checked_in", "report"]
publication_modes = ["ready"]
target_branches = ["main"]
"""


class ShiftRepositoryFixture:
    RUNTIME = "any-runtime"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        temporary = TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.source = Path(temporary.name) / "source"
        cls.source.mkdir()
        git(cls.source, "init", "-q", "-b", "main")
        (cls.source / "README.md").write_text("pilot\n", encoding="utf-8")
        git(cls.source, "add", "README.md")
        git(cls.source, "commit", "-q", "-m", "Initial")

    def prepare_repository(self, root):
        checkout = root / "checkout"
        git(root, "clone", "-q", "--shared", "-b", "main", str(self.source), str(checkout))
        return checkout, self.source.as_uri()

    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        checkout, remote = self.prepare_repository(root)
        (root / "charter").mkdir()
        charter = root / "charter" / "charter.toml"
        charter.write_text(CHARTER + "[shift]\nmax_hours = 4\n", encoding="utf-8")
        self.config = {"base_url": self.url, "runtime": self.RUNTIME, "worktrees": str(root / "worktrees"),
                       "charter": str(charter), "session_workspace": "ws-1",
                       "repositories": {"repo": {"checkout": str(checkout), "base_branch": "main"}}}
        for repository, remote in (("repo", remote), ("other", "https://github.com/e/o.git")):
            self.assertEqual(self.request("/v1/repositories", OWNER, {"id": repository, "remote": remote})[0], 200)
        patch = mock.patch.dict(os.environ, {"PHALANX_RUNNER_TOKEN": RUNNER})
        patch.start()
        self.addCleanup(patch.stop)
        # Synthetic GitHub remotes must never reach github.com through the launch access check.
        access = mock.patch("phalanx.publication.check_access", return_value={"status": "verified"})
        access.start()
        self.addCleanup(access.stop)
        # Never probe the developer's real Claude Code or GitHub sign-in.
        probe = mock.patch.object(claude_readiness, "readiness", return_value={"blocker": None})
        self.claude_readiness = probe.start()
        self.addCleanup(probe.stop)
        self.api = APIClient(self.config["base_url"], RUNNER).call
        self.charter = load_charter(self.config)

    def item(self, repository="repo", **options):
        status, item = self.request("/v1/items", OWNER, {"repository_id": repository, "goal": "Write the report",
                                                         "target": "report", "acceptance_criteria": ["Cite files"],
                                                         **options})
        self.assertEqual(status, 201, item)
        return item

    def shift_cli(self, *arguments):
        config = Path(self.config["charter"]).parent / "shift.json"
        config.write_text(json.dumps(self.config), encoding="utf-8")
        return run_cli(["shift", "--config", str(config), *arguments])


class ShiftFixture(ShiftRepositoryFixture, SharedServerFixture):
    def setUp(self):
        super().setUp()
        self.database = self.path
