"""Claude Code readiness: every prerequisite state from synthetic tools, and Captain-scoped blocking."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from phalanx import claude_readiness, shift

from shift_fixtures import ShiftFixture

SECRETS = ("person@example.com", "Example Org", "gho_synthetic")
SIGNED_IN = json.dumps({"loggedIn": True, "email": SECRETS[0], "orgName": SECRETS[1]})
GH_SIGNED_IN = f"github.com\n  Logged in to github.com account {SECRETS[0]}\n  - Token: {SECRETS[2]}\n"


class ClaudeReadinessTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.worktrees = self.home / "direct" / "worktrees"
        self.checkout = self.home / "checkout"
        self.config = {"runtime": "claude-code", "worktrees": str(self.worktrees),
                       "claude_code_terminal": ["term"],
                       "repositories": {"repo": {"checkout": str(self.checkout)}}}
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.installed = {"claude", "gh"}
        self.replies = {"claude": (0, SIGNED_IN, "warning: synthetic"), "gh": (0, GH_SIGNED_IN, "")}
        (self.checkout / ".git").mkdir(parents=True)
        self.trust({self.checkout: True})

    def trust(self, answers):
        (self.home / ".claude.json").write_text(json.dumps({"projects": {
            path.as_posix(): {"hasTrustDialogAccepted": value} for path, value in answers.items()}}),
            encoding="utf-8")

    def check(self):
        environment = {"PATH": "/installed-later"}

        def run(argv, env, timeout):
            self.assertEqual(env, environment)
            self.calls.append(argv)
            return self.replies[Path(argv[0]).stem]

        self.calls = []
        # Tools resolve only on the writer's PATH, as when installed after the Captain started.
        with (mock.patch.object(claude_readiness.claude_code, "writer_environment", return_value=environment),
              mock.patch.object(claude_readiness.shutil, "which", side_effect=lambda name, path: (
                  f"/bin/{name}" if name in self.installed and path == environment["PATH"] else None)),
              mock.patch.object(claude_readiness, "_run", side_effect=run)):
            result = claude_readiness.readiness(self.config)
        for secret in SECRETS:
            self.assertNotIn(secret, json.dumps(result))
        return result

    def assert_action(self, result, check, state, actor, fix, *, blocking):
        action, = [entry for entry in result["actions"] if entry["check"] == check]
        self.assertEqual((result["checks"][check], action["state"], action["actor"], action["blocking"]),
                         (state, state, actor, blocking))
        self.assertIn(fix, action["fix"])
        if blocking:
            self.assertIn(f"{check} {state} ({actor}: ", result["blocker"])
        else:
            self.assertIsNone(result["blocker"])

    def test_ready_uses_only_read_only_status_commands(self):
        before = (self.home / ".claude.json").read_bytes()
        result = self.check()
        self.assertEqual(result["checks"], {
            "claude_cli": "found", "claude_login": "signed_in", "gh_cli": "found", "gh_login": "signed_in",
            "claude_code_terminal": "configured"})
        self.assertEqual((result["repository_trust"], result["repository_blocks"]), ({"repo": "trusted"}, {}))
        self.assertEqual((result["actions"], result["blocker"]), ([], None))
        self.assertEqual(self.calls, [["/bin/claude", "auth", "status"],
                                      ["/bin/gh", "auth", "status", "--hostname", "github.com"]])
        self.assertEqual((self.home / ".claude.json").read_bytes(), before)

    def test_missing_tools_are_agent_fixes_and_leave_sign_in_unknown(self):
        for tool, prefix, fix in (("claude", "claude", "install Claude Code"), ("gh", "gh", "install GitHub CLI")):
            with self.subTest(tool):
                self.installed = {"claude", "gh"} - {tool}
                result = self.check()
                self.assert_action(result, f"{prefix}_cli", "missing", "agent", fix, blocking=True)
                self.assertEqual(result["checks"][f"{prefix}_login"], "unknown")

    def test_signed_out_is_an_owner_fix(self):
        self.replies["claude"] = (1, json.dumps({"loggedIn": False}), "")
        self.assert_action(self.check(), "claude_login", "signed_out", "owner", "claude auth login", blocking=True)
        self.replies["claude"] = (0, SIGNED_IN, "")
        for text in ("You are not logged into any GitHub hosts. To log in, run: gh auth login",
                     "You are not logged into any accounts on github.com"):
            self.replies["gh"] = (1, "", text)
            self.assert_action(self.check(), "gh_login", "signed_out", "owner", "gh auth login", blocking=True)

    def test_unverifiable_sign_in_is_unknown_and_does_not_block(self):
        for reply in (None, (1, "", "error: unknown command"), (0, "[]", ""), (0, json.dumps({"loggedIn": "yes"}), "")):
            with self.subTest(claude=reply):
                self.replies["claude"] = reply
                self.assert_action(self.check(), "claude_login", "unknown", "owner", "claude auth login",
                                   blocking=False)
        self.replies["claude"] = (0, SIGNED_IN, "")
        for reply in (None, (1, "", f"Failed to log in to github.com account {SECRETS[0]}: the token is invalid")):
            with self.subTest(gh=reply):
                self.replies["gh"] = reply
                self.assert_action(self.check(), "gh_login", "unknown", "owner", "gh auth login", blocking=False)

    def test_claude_is_not_run_when_that_could_create_state_or_start_a_wrapper(self):
        self.config["claude_code"] = ["wrapper", "claude"]
        self.installed.add("wrapper")
        self.assertEqual(self.check()["checks"]["claude_login"], "unknown")
        self.assertNotIn("/bin/wrapper", [call[0] for call in self.calls])
        del self.config["claude_code"]
        (self.home / ".claude.json").unlink()
        result = self.check()
        self.assertEqual((result["checks"]["claude_login"], result["repository_trust"]),
                         ("unknown", {"repo": "unknown"}))
        self.assertNotIn("/bin/claude", [call[0] for call in self.calls])
        self.assertFalse((self.home / ".claude.json").exists())

    def test_unset_terminal_is_reported_without_blocking_manual_starts(self):
        del self.config["claude_code_terminal"]
        self.assert_action(self.check(), "claude_code_terminal", "not_configured", "agent", "claude_code_terminal",
                           blocking=False)

    def test_app_writers_do_not_need_the_terminal_client(self):
        del self.config["claude_code_terminal"]
        self.installed = {"gh"}
        self.config["claude_code_launch"] = "app"
        result = self.check()
        self.assertEqual(result["checks"], {
            "gh_cli": "found", "gh_login": "signed_in"})
        self.assertIsNone(result["blocker"])
        # The terminal fallback still needs it.
        self.config["claude_code_launch"] = "app-or-terminal"
        self.assert_action(self.check(), "claude_cli", "missing", "agent", "install Claude Code", blocking=True)

    def assert_trust(self, state):
        result = self.check()
        self.assertEqual(result["repository_trust"], {"repo": state})
        self.assertIsNone(result["blocker"])
        fix = f"run `claude` in {self.checkout} "
        self.assertEqual([(action["repository"], action["actor"], action["blocking"], fix in action["fix"])
                          for action in result["actions"]],
                         [] if state == "trusted" else [("repo", "owner", state == "untrusted", True)])
        self.assertEqual(list(result["repository_blocks"]), ["repo"] if state == "untrusted" else [])

    def test_trust_is_read_from_each_main_checkout_not_its_parent_or_worktrees_folder(self):
        for answers, state in (({self.checkout: True}, "trusted"),
                               ({self.checkout: False}, "untrusted"),
                               ({self.checkout.parent: True, self.worktrees: True}, "untrusted"),
                               ({}, "untrusted")):
            with self.subTest(answers=answers):
                self.trust(answers)
                self.assert_trust(state)

    def test_undeterminable_trust_is_unknown_and_does_not_block(self):
        for text in ("{partial", "[]", '{"projects": {"/x": 1}}'):
            with self.subTest(text):
                (self.home / ".claude.json").write_text(text, encoding="utf-8")
                self.assert_trust("unknown")
        self.trust({})
        with mock.patch.object(Path, "home", return_value=self.checkout):
            self.assertEqual(claude_readiness._trust(self.config), {"repo": "unknown"})
        for setting in ({"claude_code_launch": "app"}, {"claude_code": ["wrapper", "claude"]}):
            self.assertEqual(claude_readiness._trust({**self.config, **setting}), {"repo": "unknown"})
        # A linked worktree or submodule has a .git file; its main checkout holds the answer.
        (self.checkout / ".git").rmdir()
        (self.checkout / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
        self.assert_trust("unknown")

    def test_every_blocker_is_reported_at_once_within_the_server_limit(self):
        self.installed = set()
        with mock.patch.object(claude_readiness, "INSTALL_GH", "x" * 600):
            result = self.check()
        self.assertEqual([action["check"] for action in result["actions"] if action["blocking"]],
                         ["claude_cli", "gh_cli"])
        self.assertEqual(len(result["blocker"]), claude_readiness.BLOCKER_LIMIT)

    def test_probe_is_bounded_and_tolerates_unrunnable_tools(self):
        self.assertEqual(claude_readiness._run([sys.executable, "-c", "print('ok'); raise SystemExit(3)"],
                                               None, 30), (3, "ok\n", ""))
        self.assertIsNone(claude_readiness._run([str(self.home / "absent")], None, 30))
        started = time.monotonic()
        self.assertIsNone(claude_readiness._run([sys.executable, "-c", "import time; time.sleep(30)"], None, 0.5))
        self.assertLess(time.monotonic() - started, 15)


class ClaudeReadinessPickupTest(ShiftFixture, unittest.TestCase):
    RUNTIME = "claude-code"
    BLOCKED = {"blocker": "Claude Code launch blocked: gh_login signed_out (owner: run `gh auth login`)"}

    def test_command_needs_neither_credentials_nor_registration(self):
        self.claude_readiness.return_value = self.BLOCKED
        with mock.patch.dict(os.environ):
            del os.environ["PHALANX_RUNNER_TOKEN"]
            result = self.shift_cli("claude-readiness")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.BLOCKED)
        self.config["runtime"] = "copilot-app"
        self.assertIn("runtime is claude-code", self.shift_cli("claude-readiness").stderr)

    def test_blocker_from_registration_is_scoped_to_its_captain_and_clears(self):
        item = self.item()
        route = f"/v1/operator/items/{item['id']}"
        self.claude_readiness.return_value = self.BLOCKED
        started = shift.start(self.api, self.charter, "claude-captain", config=self.config)
        captain = started["captain"]["id"]
        self.assertEqual(started["runtime_readiness"], self.BLOCKED)
        pickup = self.api(route)["item"]["pickup"]
        self.assertFalse(pickup["eligible"])
        self.assertIn("gh auth login", pickup["reason"])
        self.assertIn("launch blocker", pickup["trigger"])
        summaries = self.api("/v1/captains?view=summary")["captains"]
        self.assertEqual([row["launch_blocker"] for row in summaries if row["id"] == captain],
                         [self.BLOCKED["blocker"]])
        for launch in (lambda: shift.launch(self.api, self.config, self.charter, captain, item["id"]),
                       lambda: shift.launch_fill(self.api, self.config, self.charter, captain)):
            with self.assertRaisesRegex(ValueError, "gh auth login"):
                launch()
        self.assertIsNone(self.api(route)["item"]["writer"])
        status, refused = self.request(
            f"/v1/items/{item['id']}/executions/{item['execution']['id']}/writer", os.environ["PHALANX_RUNNER_TOKEN"],
            {"captain_id": captain, "runtime": self.RUNTIME, "nonce": "n" * 22, "token_digest": "0" * 64,
             "expected_version": item["execution"]["version"]})
        self.assertEqual(status, 409, refused)
        self.assertIn("gh auth login", refused["detail"])

        other = shift.start(self.api, self.charter, "other-captain",
                            config={**self.config, "runtime": "copilot-app"})["captain"]["id"]
        self.assertEqual(self.api(route)["item"]["pickup"]["captain_ids"], [other])

        self.claude_readiness.return_value = {"blocker": None}
        filled = shift.launch_fill(self.api, self.config, self.charter, captain)
        self.assertEqual(filled["launches"][0]["writer"]["captain_id"], captain)
        self.assertNotIn("launch_blocker", self.api(f"/v1/captains/{captain}")["pickup"])

    def test_missing_trust_holds_back_only_its_repository_until_a_heartbeat_sees_the_answer(self):
        item = self.item()
        route = f"/v1/operator/items/{item['id']}"
        reason = "Folder trust needed: owner: run `claude` in checkout"
        self.claude_readiness.return_value = {"blocker": None, "repository_blocks": {"repo": reason}}
        captain = shift.start(self.api, self.charter, "claude-captain", config=self.config)["captain"]
        self.assertEqual(captain["pickup"]["repositories"]["repo"], reason)
        self.assertNotIn("launch_blocker", captain["pickup"])
        self.assertFalse(self.api(route)["item"]["pickup"]["eligible"])
        with self.assertRaisesRegex(ValueError, "Folder trust needed"):
            shift.launch(self.api, self.config, self.charter, captain["id"], item["id"])
        self.claude_readiness.return_value = {"blocker": None, "repository_blocks": {}}
        shift.heartbeat(self.api, self.charter, captain["id"], config=self.config)
        self.assertEqual(self.api(route)["item"]["pickup"]["captain_ids"], [captain["id"]])

    def test_wake_reports_a_blocker_that_appears_after_registration(self):
        captain = shift.start(self.api, self.charter, "claude-captain", config=self.config)["captain"]["id"]
        self.claude_readiness.return_value = self.BLOCKED
        beat = shift.heartbeat(self.api, self.charter, captain, config=self.config)
        self.assertEqual(beat["runtime_readiness"], self.BLOCKED)
        self.assertEqual(beat["captain"]["pickup"]["launch_blocker"], self.BLOCKED["blocker"])


if __name__ == "__main__":
    unittest.main()
