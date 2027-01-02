from contextlib import closing
from datetime import UTC, datetime, timedelta
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from phalanx import prepared_checks, prepared_native, shift, shift_cli, workspaces
from phalanx.api_client import APIClient, APIError
from phalanx.charter import load_charter
from phalanx.flag_actions import required_flag_actions
from phalanx.github import GitHubError
from phalanx.issue_scout_client import scout as shift_scout
from phalanx.work_cli import credential

from fixtures import OWNER, RUNNER, connect, git, run_cli, write_transaction
from shift_fixtures import CHARTER, ShiftFixture


class PreparedChecksTest(unittest.TestCase):
    def test_rotation_advances_across_captains_only_on_maintenance(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            remotes = {name: f"https://example.test/{name}" for name in ("web", "app")}
            config = {"worktrees": str(root / "worktrees"), "repositories": {}}
            for name in remotes:
                directory = root / name
                directory.mkdir()
                (directory / "lock.sha256").touch()
                config["repositories"][name] = {
                    "checks_environment": f'& "{directory / "checks.ps1"}"',
                }
            api = mock.Mock()
            first = {"state": "active", "live": True, "wake_count": 1,
                     "pickup": {"repositories": {"app": None, "web": None}}}
            successor = {**first, "wake_count": 1}
            paused = {**first, "state": "ended"}
            with mock.patch.object(prepared_checks, "_refresh", return_value=True) as refresh:
                for captain in (first, paused, successor):
                    self.assertEqual(prepared_checks.refresh_prepared_checks(api, config, captain, [], remotes), [])
            self.assertEqual([call.args[0].name for call in refresh.call_args_list], ["app", "web"])

    def test_prepared_cache_rejects_an_incompatible_nested_playwright_copy(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy, staged = root / "legacy", root / "staging"
            directories = [legacy / "node_modules", staged / "node_modules",
                           staged / "node_modules" / "example" / "node_modules"]
            descriptor = json.dumps({"browsers": [
                {"name": "chromium", "revision": "1234", "installByDefault": True},
                {"name": "chromium-headless-shell", "revision": "1234", "installByDefault": True},
                {"name": "chromium-tip-of-tree", "revision": "9999", "installByDefault": False},
                {"name": "firefox", "revision": "1509", "installByDefault": True},
                {"name": "webkit", "revision": "2248", "installByDefault": True},
                {"name": "ffmpeg", "revision": "1011", "installByDefault": True},
                {"name": "winldd", "revision": "1007", "installByDefault": False},
            ]})
            for directory in directories:
                package = directory / "playwright-core"
                package.mkdir(parents=True)
                (package / "browsers.json").write_text(descriptor, encoding="utf-8")
            exe = legacy / "ms-playwright" / "chromium-1234" / "chrome-win64" / "chrome.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"prepared executable")
            shell = (legacy / "ms-playwright" / "chromium_headless_shell-1234"
                     / "chrome-headless-shell-win64" / "chrome-headless-shell.exe")
            with self.assertRaisesRegex(shift.ShiftError, "missing for chromium_headless_shell-1234"):
                prepared_checks._require_prepared_browsers(legacy, staged)
            shell.parent.mkdir(parents=True)
            shell.write_bytes(b"prepared executable")
            for path in ("firefox-1509/firefox/firefox.exe", "webkit-2248/Playwright.exe",
                         "ffmpeg-1011/ffmpeg-win64.exe"):
                executable = legacy / "ms-playwright" / path
                executable.parent.mkdir(parents=True)
                executable.write_bytes(b"prepared executable")
            with self.assertRaisesRegex(shift.ShiftError, "missing for winldd-1007"):
                prepared_checks._require_prepared_browsers(legacy, staged)
            helper = legacy / "ms-playwright" / "winldd-1007" / "PrintDeps.exe"
            helper.parent.mkdir()
            helper.write_bytes(b"prepared executable")
            metadata = prepared_checks._require_prepared_browsers(legacy, staged)
            self.assertIn("winldd-1007/PrintDeps.exe", metadata["installed"])
            (legacy / "node_modules" / "playwright-core" / "browsers.json").unlink()
            prepared_checks._require_prepared_browsers(legacy, staged)
            exe.unlink()
            with self.assertRaisesRegex(shift.ShiftError, "Playwright browser executable is missing"):
                prepared_checks._require_prepared_browsers(legacy, staged)
            exe.write_bytes(b"prepared executable")
            (directories[-1] / "playwright-core" / "browsers.json").write_text(
                '{"browsers":[{"name":"chromium","revision":"5678"}]}', encoding="utf-8")
            with self.assertRaisesRegex(shift.ShiftError, "Playwright browsers changed"):
                prepared_checks._require_prepared_browsers(legacy, staged)

    def test_skipped_root_prepare_hook_is_not_safe_to_stamp(self):
        with self.assertRaisesRegex(shift.ShiftError, "base manifest has npm install hooks"):
            prepared_checks._require_no_root_hooks(b'{"scripts":{"prepare":"node patch-dependencies.js"}}')

    def test_heartbeat_mapping_publishes_only_complete_reviewed_native_files(self):
        for version in ("12.9.0", "12.9.1"):
            with self.subTest(version=version):
                self._check_heartbeat_native_refresh(version)

    def _check_heartbeat_native_refresh(self, version):
        def registry(name, version, **metadata):
            return {"version": version,
                    "resolved": f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz",
                    "integrity": "sha512-" + "A" * 86 + "==", **metadata}

        packages = {
            "node_modules/esbuild": registry("esbuild", "0.25.12", hasInstallScript=True),
            "node_modules/@esbuild/win32-x64": registry("@esbuild/win32-x64", "0.25.12", optional=True),
            "node_modules/fsevents": registry("fsevents", "2.3.3", hasInstallScript=True, optional=True, os=["darwin"]),
            "node_modules/better-sqlite3": registry("better-sqlite3", version, hasInstallScript=True),
        }
        sqlite = prepared_native.SQLITE_PREBUILDS[version]
        if version == "12.9.0":
            with self.assertRaisesRegex(shift.ShiftError, "without a reviewed prebuild"):
                prepared_native.recipes({"node_modules/better-sqlite3": packages["node_modules/better-sqlite3"]},
                                        "win32-x64-115")
            packages["node_modules/better-sqlite3"]["integrity"] = (
                "sha512-wqUv4Gm3toFpHDQmaKD4QhZm3g1DjUBI0yzS4UBl6lElUmXFYdTQmmEDpAFa5o8FiFiymURypEnfVHzILKaxqQ=="
            )
        esbuild, binary_pin = prepared_native.ESBUILD_PINS["0.25.12"]
        packages["node_modules/esbuild"]["integrity"] = esbuild
        packages["node_modules/@esbuild/win32-x64"]["integrity"] = binary_pin
        vendor_path = "vendor/graphiti-fixture.tgz"
        vendor_bytes = b"vendored archive"
        vendor_integrity = base64.b64encode(hashlib.sha512(vendor_bytes).digest()).decode("ascii")
        packages["node_modules/graphiti"] = {"resolved": f"file:{vendor_path}",
                                            "integrity": f"sha512-{vendor_integrity}"}
        lock = json.dumps({"packages": packages}).encode()
        binary = b"reviewed native binary"
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment = root / "heartbeat"
            environment.mkdir()
            mapping = {"checkout": str(root / "checkout"), "base_branch": "main",
                       "checks_environment": f'& "{environment / "checks.ps1"}"'}
            self.assertIsNone(prepared_checks._environment_root(mapping))
            (environment / "lock.sha256").touch()
            self.assertEqual(prepared_checks._environment_root(mapping), environment)
            prebuilds = environment / "prebuilds"
            prebuilds.mkdir()
            archive = prebuilds / f"better-sqlite3-v{version}-node-v115-win32-x64.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                member = tarfile.TarInfo(prepared_native.SQLITE_MEMBER)
                member.size = len(binary)
                tar.addfile(member, io.BytesIO(binary))
            original = archive.read_bytes()
            fixture = sqlite._replace(archive_bytes=len(original),
                                      archive_sha256=hashlib.sha256(original).hexdigest(),
                                      binary_sha256=hashlib.sha256(binary).hexdigest())

            def install(staging, *, timeout, node_directory):
                self.assertEqual((staging / "package-lock.json").read_bytes(), lock)
                self.assertFalse(staging.is_relative_to(root / "worktrees"))
                self.assertEqual((staging / vendor_path).read_bytes(), vendor_bytes)
                for location in ("esbuild", "@esbuild/win32-x64", "better-sqlite3", "graphiti"):
                    package = staging / "node_modules" / location
                    package.mkdir(parents=True)
                    (package / "package.json").write_text("{}")
                (staging / "node_modules/@esbuild/win32-x64/esbuild.exe").write_bytes(b"registry prebuild")

            read_blobs = mock.Mock()
            with mock.patch.object(prepared_checks, "_base_inputs", return_value=(b"{}", lock, read_blobs)), \
                 mock.patch.object(prepared_checks, "_node_runtime", return_value="win32-x64-115") as runtime, \
                 mock.patch.object(prepared_checks, "install_npm", side_effect=install) as npm, \
                 mock.patch.dict(prepared_native.SQLITE_PREBUILDS, {version: fixture}):
                def refresh():
                    return prepared_checks._refresh(environment, "remote", mapping, root / "worktrees")

                runtime.return_value = "win32-x64-127"
                with self.assertRaisesRegex(shift.ShiftError, "without a reviewed prebuild"):
                    refresh()
                runtime.return_value = "win32-x64-115"
                archive.write_bytes(b"unverified")
                with self.assertRaisesRegex(shift.ShiftError, "archive checksum"):
                    refresh()
                npm.assert_not_called()
                archive.write_bytes(original)
                read_blobs.return_value = {vendor_path: b"unexpected archive"}
                with self.assertRaisesRegex(shift.ShiftError, "does not match its lockfile integrity"):
                    refresh()
                npm.assert_not_called()
                read_blobs.return_value = {vendor_path: vendor_bytes}
                self.assertTrue(refresh())
                target = root / "heartbeat.phalanx-npm"
                metadata = json.loads((target / "managed-checks.json").read_text())
                self.assertEqual(metadata["runtime"], "win32-x64-115")
                installed = target / "node_modules" / "better-sqlite3" / prepared_native.SQLITE_MEMBER
                self.assertEqual(installed.read_bytes(), binary)
                self.assertTrue(refresh())
                npm.assert_called_once()
                installed.write_bytes(b"damaged")
                self.assertTrue(refresh())
                self.assertEqual(installed.read_bytes(), binary)
                self.assertEqual(npm.call_count, 2)
                self.assertEqual((target / "lock.sha256").read_text().strip(), hashlib.sha256(lock).hexdigest())
                self.assertIsNone(metadata["playwright"])

    def test_matching_stamp_repairs_empty_legacy_and_incomplete_preferred_tree(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            legacy = root / "checks"
            managed = root / "checks.phalanx-npm"
            (legacy / "node_modules").mkdir(parents=True)
            lock = b'{"packages":{"node_modules/tool":{"bin":{"tool":"cli.js"}}}}\n'
            (legacy / "lock.sha256").write_text(hashlib.sha256(lock).hexdigest())
            mapping = {"checkout": str(root / "checkout"), "base_branch": "main"}

            def populate(directory):
                tool = directory / "node_modules" / "tool"
                tool.mkdir(parents=True, exist_ok=True)
                (tool / "package.json").write_text("{}")
                shims = tool.parent / ".bin"
                shims.mkdir(exist_ok=True)
                (shims / "tool").touch()
                if os.name == "nt":
                    (shims / "tool.cmd").touch()

            def install(staging, *, timeout, node_directory):
                self.assertEqual((staging / "package-lock.json").read_bytes(), lock)
                populate(staging)

            with mock.patch.object(prepared_checks, "_base_inputs", return_value=(b"{}", lock, mock.Mock())), \
                 mock.patch.object(prepared_checks, "install_npm", side_effect=install) as npm:
                for count in (1, 2):
                    self.assertTrue(prepared_checks._refresh(legacy, "remote", mapping, root / "worktrees"))
                    self.assertTrue((managed / "node_modules" / ".bin" / "tool").is_file())
                    self.assertEqual(npm.call_count, count)
                    if count == 1:
                        populate(legacy)
                        shim = "tool.cmd" if os.name == "nt" else "tool"
                        (managed / "node_modules" / ".bin" / shim).unlink()
                self.assertTrue(prepared_checks._refresh(legacy, "remote", mapping, root / "worktrees"))
                self.assertEqual(npm.call_count, 2)

    def test_matching_legacy_v1_lock_accepts_prepared_install_but_never_reinstalls(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            legacy = root / "checks"
            package = legacy / "node_modules" / "tool"
            package.mkdir(parents=True)
            (package / "package.json").write_text("{}")
            lock = b'{"lockfileVersion":1,"dependencies":{"tool":{"version":"1.0.0"}}}\n'
            (legacy / "lock.sha256").write_text(hashlib.sha256(lock).hexdigest())
            mapping = {"checkout": str(root / "checkout"), "base_branch": "main"}
            with mock.patch.object(prepared_checks, "_base_inputs", return_value=(b"{}", lock, mock.Mock())), \
                 mock.patch.object(prepared_checks, "install_npm") as npm:
                self.assertTrue(prepared_checks._refresh(legacy, "remote", mapping, root / "worktrees"))
                (package / "package.json").unlink()
                with self.assertRaisesRegex(shift.ShiftError, "requires an npm lockfile with package install metadata"):
                    prepared_checks._refresh(legacy, "remote", mapping, root / "worktrees")
                npm.assert_not_called()

    def test_publication_refuses_unowned_sibling_and_recovers_owned_unstamped_tree(self):
        with TemporaryDirectory() as temporary:
            parent = Path(temporary).resolve()
            legacy, target = parent / "checks", parent / "checks.phalanx-npm"
            legacy.mkdir()
            target.mkdir()
            stamp = target / "lock.sha256"
            stamp.write_text("unrelated", encoding="ascii")
            staging = parent / "staging" / "next"
            (staging / "node_modules").mkdir(parents=True)
            with self.assertRaisesRegex(shift.ShiftError, "not owned by this environment"):
                prepared_checks._publish(legacy, target, staging, "new")
            self.assertEqual(stamp.read_text(encoding="ascii"), "unrelated")
            target.rename(parent / "unrelated")
            prepared_checks._publish(legacy, target, staging, "first")
            self.assertEqual((legacy / ".phalanx-npm-owner").read_bytes(),
                             (target / ".phalanx-npm-owner").read_bytes())
            # A stopped publisher may already have retired the stamp.
            stamp.unlink()
            (staging / "node_modules").mkdir(parents=True)
            prepared_checks._publish(legacy, target, staging, "new")
            self.assertEqual(stamp.read_text(encoding="ascii"), "new\n")
            self.assertTrue((target / "node_modules").is_dir())


class ShiftWakeTest(ShiftFixture, unittest.TestCase):
    def _bound_writer(self, captain, session):
        item = self.item(target="checked_in")
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}"
        self.api(route + "/writer", method="PATCH", body={
            "captain_id": captain, "writer_id": launched["writer"]["id"], "session_id": session})
        return launched, route

    def test_wake_surfaces_external_wait_only_when_all_referenced_prs_are_terminal(self):
        captain = shift.start(self.api, self.charter, "resume-captain", config=self.config)["captain"]["id"]
        writer, route = self._bound_writer(captain, "parked-writer")
        base_url, token = credential(Path(writer["worktree"]))
        writer_api = APIClient(base_url, token).call
        binding = writer_api("/v1/writer")
        writer_api(route + "/result", body={
            "attempt_id": binding["writer"]["attempt_id"], "stage": "development",
            "expected_version": binding["version"], "outcome": "external_wait",
            "wait": {"reason": "Wait for prerequisites",
                     "trigger": "[PR #27](https://github.com/e/o/pull/27), other #28, "
                                "#30/#31; wait for #32 and https://github.com/e/o/pull/33/files"}})

        def wake():
            return shift.wake(self.api, self.charter, captain, config=self.config)

        with mock.patch.dict(os.environ, {"PHALANX_GITHUB_TOKEN": "fixture"}), \
                mock.patch.object(shift, "GitHubClient") as github:
            lookup = github.return_value.get_pull_request
            merged = SimpleNamespace(state="closed", merged=True)
            closed = SimpleNamespace(state="closed", merged=False)
            lookup.side_effect = [merged, closed, merged, merged, merged, SimpleNamespace(state="open", merged=False)]
            self.assertEqual(wake()["resume_trigger_met"], [])
            lookup.side_effect = [merged, closed, GitHubError("get pull request", "unavailable"), merged, merged, merged]
            uncertain = wake()
            self.assertEqual(uncertain["resume_trigger_met"], [])
            self.assertIn("https://github.com/e/o/pull/30", uncertain["resume_trigger_observation_errors"])
            lookup.side_effect = [merged, closed, merged, merged, merged, merged]
            observed = wake()
            entry, = observed["resume_trigger_met"]
            self.assertEqual(entry["session_id"], "parked-writer")
            self.assertEqual(entry["execution_id"], writer["execution_id"])
            self.assertEqual(entry["pull_requests"], {"https://github.com/e/o/pull/27": "merged",
                                                      "https://github.com/e/o/pull/28": "closed",
                                                      "https://github.com/e/o/pull/30": "merged",
                                                      "https://github.com/e/o/pull/31": "merged",
                                                      "https://github.com/e/o/pull/32": "merged",
                                                      "https://github.com/e/o/pull/33": "merged"})
            self.assertEqual(observed["status"]["items"][0]["status"], "waiting_for_external")

    def test_wake_flags_old_binding_without_progress_but_respects_threshold_and_recent_progress(self):
        captain = shift.start(self.api, self.charter, "stall-captain", config=self.config)["captain"]["id"]
        writer, route = self._bound_writer(captain, "stalled-writer")
        old = (datetime.now(UTC) - timedelta(minutes=35)).isoformat()
        with write_transaction(self.database) as db:
            db.execute("UPDATE writers SET confirmed_at=? WHERE id=?", (old, writer["writer"]["id"]))
            db.execute("UPDATE operator_progress SET last_advanced_at=? WHERE execution_id=?",
                       (old, writer["execution_id"]))
        observed = shift.wake(self.api, self.charter, captain, config=self.config)
        entry, = observed["writer_stalled"]
        self.assertEqual(entry["session_id"], "stalled-writer")
        self.assertIsNone(entry["last_progress_at"])
        relaxed = shift.wake(self.api, self.charter, captain,
                             config={**self.config, "writer_stall_seconds": 3600})
        self.assertEqual(relaxed["writer_stalled"], [])
        base_url, token = credential(Path(writer["worktree"]))
        writer_api = APIClient(base_url, token).call

        def pause_dispatch(paused):
            self.assertEqual(self.request("/v1/dispatch/settings", OWNER, {"paused": paused}, method="PUT")[0], 200)

        pause_dispatch(True)
        self.assertTrue(shift.wake(self.api, self.charter, captain, config=self.config)["writer_stalled"])
        binding = writer_api("/v1/writer")
        writer_api(route + "/result", body={
            "attempt_id": binding["writer"]["attempt_id"], "stage": "development",
            "expected_version": binding["version"], "outcome": "succeeded", "candidate": "a" * 40})
        queued = shift.wake(self.api, self.charter, captain, config=self.config)
        self.assertEqual(queued["status"]["items"][0]["status"], "queued")
        with write_transaction(self.database) as db:
            db.execute("UPDATE executions SET ready_since=? WHERE id=?",
                       (int(datetime.fromisoformat(old).timestamp() * 1000), writer["execution_id"]))
        pause_dispatch(False)
        self.assertEqual(shift.wake(self.api, self.charter, captain, config=self.config)["writer_stalled"], [])
        with write_transaction(self.database) as db:
            db.execute("UPDATE operator_progress SET last_advanced_at=? WHERE execution_id=?",
                       (old, writer["execution_id"]))
        self.assertTrue(shift.wake(self.api, self.charter, captain, config=self.config)["writer_stalled"])
        pause_dispatch(True)
        self.assertEqual(shift.wake(self.api, self.charter, captain, config=self.config)["writer_stalled"], [])
        pause_dispatch(False)
        with write_transaction(self.database) as db:
            db.execute("UPDATE writers SET building=0, building_requested_at=? WHERE id=?",
                       (old, writer["writer"]["id"]))
        self._bound_writer(captain, "occupying-builder")

        def set_building_limit(limit):
            self.assertEqual(self.request("/v1/dispatch/settings", OWNER, {
                "max_building_writers": limit, "max_writers": 2}, method="PUT")[0], 200)

        def stalled_sessions():
            return [entry["session_id"] for entry in
                    shift.wake(self.api, self.charter, captain, config=self.config)["writer_stalled"]]

        set_building_limit(1)
        self.assertEqual(stalled_sessions(), [])
        set_building_limit(2)
        self.assertEqual(stalled_sessions(), ["stalled-writer"])

        with write_transaction(self.database) as db:
            db.execute("UPDATE executions SET state_json=json_set(state_json, '$.status', 'running', '$.wait', NULL)"
                       " WHERE id=?", (writer["execution_id"],))
        set_building_limit(1)
        self.assertEqual(stalled_sessions(), [])
        set_building_limit(2)
        self.assertEqual(stalled_sessions(), ["stalled-writer"])
        writer_api("/v1/writer/progress", body={"note": "Unblocked"})
        self.assertEqual(stalled_sessions(), [])

    def test_wake_requires_quarantine_intake_until_an_open_item_names_the_flag(self):
        captain = shift.start(self.api, self.charter, "flaky-action", config=self.config)["captain"]["id"]
        kind = "flaky_test_suspected_" + "a" * 24
        self.api("/v1/flags", method="PUT", body={
            "kind": kind, "reason": "repo: test failed, then passed",
            "recovery": "Captain: quarantine and investigate",
        })

        def actions():
            wake = shift.wake(self.api, self.charter, captain, config=self.config)
            return [action for action in wake["required_flag_actions"] if action["flag"]["kind"] == kind]

        action, = actions()
        self.assertEqual(action["remedy_reference"], kind)
        self.assertIn("phx shift prompt flaky-tests", action["instruction"])
        self.assertIn("phx shift prompt intake", action["instruction"])
        self.item(goal=f"Quarantine and investigate {kind}")
        self.assertEqual(actions(), [])

    def test_escalated_problem_notifies_the_owner_until_a_captain_clears_it(self):
        captain = shift.start(self.api, self.charter, "escalating", config=self.config)["captain"]["id"]
        item = self.item()
        command = ["escalate", "--captain", captain, "--item", item["id"], "--execution", item["execution"]["id"]]

        def escalated():
            return [flag for flag in self.api("/v1/flags")["flags"] if flag["kind"] == "owner_action"]

        unknown = [*command[:2], "0" * 32, *command[3:], "--reason", "Problem", "--action", "Act"]
        refused = self.shift_cli(*unknown)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("is not live", refused.stderr)
        self.assertEqual(escalated(), [])
        raised = self.shift_cli(*command, "--reason", "Three repairs failed", "--action", "Choose a branch to keep")
        self.assertEqual(raised.returncode, 0, raised.stderr)
        flag, = escalated()
        self.assertTrue(flag["notify_owner"])
        self.assertEqual(flag["captain_id"], captain, "The escalation records who escalated")
        self.assertEqual((flag["reason"], flag["recovery"]), ("Three repairs failed", "Choose a branch to keep"))
        action, = required_flag_actions([flag], [], captain)
        self.assertIn("--clear", action["instruction"])
        self.assertEqual(self.shift_cli(*command, "--clear").returncode, 0)
        self.assertEqual(escalated(), [])
        self.assertNotEqual(self.shift_cli(*command, "--reason", "No action").returncode, 0)

    def test_captain_reviews_a_past_merge_flag_from_the_command_line(self):
        captain = shift.start(self.api, self.charter, "reviewing", config=self.config)["captain"]["id"]
        item = self.item()
        result = self.shift_cli("review-flag", "--captain", captain, "--item", item["id"],
                                "--execution", item["execution"]["id"],
                                "--kind", "independent_review_gate_violation", "--outcome", "Merged by the owner")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("flag-review", result.stderr, "The command reaches the server, which has no such flag to review")

    def test_failed_and_missing_post_merge_checks_require_captain_action(self):
        flags = [{"source": "server", "kind": kind, "item_id": "item", "execution_id": kind,
                  "reason": f"Tests on merge commit {'a' * 40}", "recovery": "Inspect"}
                 for kind in ("deployment_failed", "deployment_missing")]
        actions = required_flag_actions(flags, [], "captain")
        self.assertEqual([action["flag"]["kind"] for action in actions], ["deployment_failed", "deployment_missing"])
        self.assertIn("fix or revert", actions[0]["instruction"])
        linked = [{"goal": f"Fix main {actions[0]['remedy_reference']}"}]
        self.assertEqual(len(required_flag_actions(flags, linked, "captain")), 1)

    def test_wake_requires_orphan_cleanup_until_the_exact_live_writer_is_retained(self):
        predecessor = shift.start(self.api, self.charter, "predecessor", config=self.config)["captain"]["id"]
        item = self.item()
        launched = shift.launch(self.api, self.config, self.charter, predecessor, item["id"])
        writer = launched["writer"]["id"]
        self.api(f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer", method="PATCH", body={
            "captain_id": predecessor, "writer_id": writer, "session_id": "still-live",
        })
        shift.heartbeat(self.api, self.charter, predecessor, state="ended")
        captain = shift.start(self.api, self.charter, "successor", config=self.config)["captain"]["id"]
        shift.heartbeat(self.api, self.charter, captain, sessions=[{"id": "orphan", "name": "Orphan [phx]"}])

        def wake():
            result = shift.wake(self.api, self.charter, captain, config=self.config)
            actions = {action["flag"]["session_id"]: action for action in result["required_flag_actions"]
                       if action["flag"]["kind"] == "orphan_session"}
            return actions, result["status"]["flags"]

        reason = f"Retained for live writer {writer}: preserve native creator authority"
        for session in ("orphan", "predecessor"):
            self.api("/v1/session-archives", method="PUT", body={
                "session_id": session, "reported_by": "successor", "outcome": "blocked",
                "reason": reason if session == "orphan" else "Active child needs creator",
            })
        actions, _ = wake()
        self.assertIn("phx shift archive-status", actions["orphan"]["instruction"])
        self.assertNotEqual(actions["orphan"]["remedy_reference"], actions["predecessor"]["remedy_reference"])
        self.api("/v1/session-archives", method="PUT", body={
            "session_id": "predecessor", "reported_by": "successor", "outcome": "blocked", "reason": reason,
        })
        actions, flags = wake()
        self.assertIn("orphan", actions)
        self.assertNotIn("predecessor", actions)
        self.assertNotIn("predecessor", {flag.get("session_id") for flag in flags})
        with write_transaction(self.database) as db:
            db.execute("UPDATE writers SET ended_at=? WHERE id=?", (datetime.now(UTC).isoformat(), writer))
        actions, flags = wake()
        self.assertIn("predecessor", actions)
        self.assertIn("Retention is no longer verified", actions["predecessor"]["flag"]["recovery"])
        self.item(goal=f"Investigate the orphan session {actions['orphan']['remedy_reference']}")
        actions, _ = wake()
        self.assertNotIn("orphan", actions)
        self.api("/v1/session-archives", method="PUT", body={
            "session_id": "predecessor", "reported_by": "successor", "outcome": "refused",
            "reason": "Only the creator may archive this session",
        })
        result = shift.wake(self.api, self.charter, captain, config=self.config)
        self.assertEqual(result["owner_cleanup_sessions"], ["predecessor"])
        self.assertFalse(any(action["flag"].get("session_id") == "predecessor"
                             for action in result["required_flag_actions"]))

    def _prepared_web(self):
        root = Path(self.config["worktrees"]).parent
        origin = root / "web-origin"
        origin.mkdir()
        git(origin, "init", "-q", "-b", "main")
        (origin / "package.json").write_text('{"name":"web"}\n', encoding="utf-8")
        (origin / "package-lock.json").write_text('{"lockfileVersion":3,"packages":{}}\n', encoding="utf-8")
        git(origin, "add", "package.json", "package-lock.json")
        git(origin, "commit", "-m", "Initial web")
        checkout = root / "web-checkout"
        git(root, "clone", "-q", str(origin), str(checkout))
        environment = root / "prepared checks"
        environment.mkdir()
        (environment / "node_modules").mkdir()
        (environment / "node_modules" / "old").touch()
        playwright = environment / "node_modules" / "playwright-core"
        playwright.mkdir()
        (playwright / "browsers.json").write_text('{"browsers":[]}\n', encoding="utf-8")
        (environment / "ms-playwright").mkdir()
        (environment / "lock.sha256").write_text(
            hashlib.sha256(b'{"lockfileVersion":3,"packages":{}}\n').hexdigest() + "\n", encoding="ascii")
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "web", "remote": origin.as_uri()})[0], 200)
        self.config["repositories"]["web"] = {
            "checkout": str(checkout), "base_branch": "main",
            "checks_environment": f'& "{environment / "checks.ps1"}"',
        }
        return origin, checkout, environment

    def test_wake_refreshes_from_remote_base_not_the_dirty_checkout_and_skips_a_current_hash(self):
        origin, checkout, environment = self._prepared_web()
        captain = shift.start(self.api, self.charter, "checks-refresh", config=self.config)["captain"]["id"]
        (checkout / "package-lock.json").write_text("dirty", encoding="utf-8")
        vendor = "vendor/fixture.tgz"
        vendored_bytes = b"tracked tarball"
        integrity = base64.b64encode(hashlib.sha512(vendored_bytes).digest()).decode("ascii")
        normalized_lock = json.dumps({"lockfileVersion": 3, "name": "web", "packages": {
            "node_modules/vendor-fixture": {"resolved": f"file:{vendor}", "integrity": f"sha512-{integrity}"},
        }}) + "\n"
        lockfile = normalized_lock.replace("\n", "\r\n").encode("utf-8-sig")
        (origin / "package-lock.json").write_bytes(lockfile)
        (origin / "vendor").mkdir()
        (origin / vendor).write_bytes(vendored_bytes)
        (checkout / "vendor").mkdir()
        (checkout / vendor).write_bytes(b"untracked checkout bytes")
        git(origin, "-c", "core.autocrlf=false", "add", "package-lock.json", vendor)
        git(origin, "commit", "-m", "Change base lockfile")

        def install(staging, *, timeout, node_directory):
            self.assertEqual((staging / "package.json").read_text(encoding="utf-8"), '{"name":"web"}\n')
            self.assertEqual((staging / "package-lock.json").read_bytes(), lockfile)
            self.assertEqual((staging / vendor).read_bytes(), vendored_bytes)
            package = staging / "node_modules" / "vendor-fixture"
            package.mkdir(parents=True)
            (package / "package.json").write_text("{}")
            playwright = staging / "node_modules" / "playwright-core"
            playwright.mkdir(parents=True)
            (playwright / "browsers.json").write_bytes(
                (environment / "node_modules" / "playwright-core" / "browsers.json").read_bytes())

        with mock.patch("phalanx.prepared_checks.install_npm", side_effect=install) as npm:
            for _ in range(2):
                api = mock.Mock(wraps=self.api)
                result = shift.wake(api, self.charter, captain, config=self.config)
                self.assertEqual(api.call_args_list.count(mock.call("/v1/repositories")), 1)
                self.assertFalse(any(flag["kind"].startswith("checks_refresh_failed_")
                                     for flag in result["status"]["flags"]))
            (environment / "node_modules" / "playwright-core" / "browsers.json").write_text(
                '{"browsers":[{"name":"chromium","revision":"1234"}]}', encoding="utf-8")
            wake = shift.wake(api, self.charter, captain, config=self.config)
            self.assertTrue(any("Playwright browsers changed" in flag["reason"]
                                for flag in wake["status"]["flags"]))
        npm.assert_called_once()
        digest = hashlib.sha256(normalized_lock.encode()).hexdigest()
        managed = environment.with_name(environment.name + ".phalanx-npm")
        self.assertEqual((managed / "lock.sha256").read_text(encoding="ascii").strip(), digest)
        self.assertTrue((managed / "node_modules" / "playwright-core" / "browsers.json").is_file())
        self.assertTrue((environment / "node_modules" / "old").exists())
        self.assertNotEqual((environment / "lock.sha256").read_text(encoding="ascii").strip(), digest)
        self.assertEqual((checkout / "package-lock.json").read_text(encoding="utf-8"), "dirty")

    def test_operator_browser_import_recovers_root_and_nested_checks_refresh(self):
        origin, _, environment = self._prepared_web()
        nested = origin / "trainyobrain" / "make-10"
        nested.mkdir(parents=True)
        (nested / "package.json").write_text('{"name":"make-10"}', encoding="utf-8")
        (environment / "nested-npm-projects.txt").write_text("trainyobrain/make-10\n", encoding="utf-8")
        lock = '{"lockfileVersion":3,"packages":{"node_modules/playwright-core":{}}}'
        for project in (origin, nested):
            (project / "package-lock.json").write_text(lock, encoding="utf-8")
        git(origin, "add", ".")
        git(origin, "commit", "-m", "Use Playwright in root and nested checks")
        browsers = {
            "chromium": "chromium-1234/chrome-win64/chrome.exe",
            "chromium-headless-shell": "chromium_headless_shell-1234/chrome-headless-shell-win64/chrome-headless-shell.exe",
            "firefox": "firefox-1234/firefox/firefox.exe",
            "webkit": "webkit-1234/Playwright.exe",
            "ffmpeg": "ffmpeg-1234/ffmpeg-win64.exe",
            "winldd": "winldd-1234/PrintDeps.exe",
        }
        descriptor = environment.parent / "browsers.json"
        contents = json.dumps({"browsers": [
            {"name": name, "revision": "1234", "installByDefault": name != "winldd"} for name in browsers
        ]}, indent=2).replace("\n", "\r\n").encode("utf-8")
        descriptor.write_bytes(contents)
        source = environment.parent / "downloaded-cache"
        for path in browsers.values():
            executable = source / path
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"browser")
        helper = source / browsers["winldd"]
        helper.unlink()
        legacy_cache = environment / "ms-playwright" / "previous-browser"
        legacy_cache.write_bytes(b"previous")
        args = ["provision-playwright", "--environment", str(environment),
                "--descriptor", str(descriptor), "--cache", str(source)]

        def install(staging, *, timeout, node_directory):
            core = staging / "node_modules" / "playwright-core"
            core.mkdir(parents=True)
            (core / "package.json").write_text("{}", encoding="utf-8")
            (core / "browsers.json").write_bytes(contents)

        captain = shift.start(self.api, self.charter, "browser-checks", config=self.config)["captain"]["id"]
        managed = environment.with_name(environment.name + ".phalanx-npm")
        with mock.patch.object(prepared_checks, "install_npm", side_effect=install):
            failed = shift.wake(self.api, self.charter, captain, config=self.config)
            flag, = [flag for flag in failed["status"]["flags"] if flag["kind"].startswith("checks_refresh_failed_")]
            self.assertIn("phx provision-playwright", flag["recovery"])
            action, = [action for action in failed["required_flag_actions"] if action["flag"] == flag]
            self.assertIn("phx provision-playwright --environment", action["instruction"])
            self.assertFalse(managed.exists())
            result = run_cli(args)
            self.assertEqual(result.returncode, 1)
            self.assertIn("missing for winldd-1234", result.stderr)
            self.assertEqual(legacy_cache.read_bytes(), b"previous")
            helper.write_bytes(b"browser")
            result = run_cli(args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["descriptor_sha256"], hashlib.sha256(contents).hexdigest())
            recovered = shift.wake(self.api, self.charter, captain, config=self.config)
        self.assertFalse(any(entry["kind"] == flag["kind"] for entry in recovered["status"]["flags"]))
        self.assertFalse(any(action["flag"]["kind"] == flag["kind"] for action in recovered["required_flag_actions"]))
        metadata = json.loads((managed / "managed-checks.json").read_bytes())
        self.assertEqual(metadata["playwright"]["installed"], sorted(browsers.values()))
        self.assertTrue((managed / "projects" / "trainyobrain!make-10" / "lock.sha256").is_file())

    def test_wake_publishes_root_and_nested_origin_projects_as_one_tree(self):
        origin, checkout, environment = self._prepared_web()
        name = "trainyobrain/make-10"
        node = environment.parent / "node-24"
        node.mkdir()
        (environment / "node-runtime.txt").write_text(str(node), encoding="utf-8")
        (environment / "nested-npm-projects.txt").write_text(name + "\n", encoding="utf-8")
        nested = origin / name
        vendor = "vendor/fixture.tgz"
        archive = b"nested tracked tarball"
        (nested / vendor).parent.mkdir(parents=True)
        (nested / vendor).write_bytes(archive)
        (nested / "package.json").write_text('{"name":"make-10"}', encoding="utf-8")
        integrity = base64.b64encode(hashlib.sha512(archive).digest()).decode("ascii")
        lock_data = {"lockfileVersion": 3, "packages": {
            "node_modules/fixture": {"resolved": f"file:{vendor}", "integrity": f"sha512-{integrity}"},
            "node_modules/esbuild": {
                "version": "0.28.2", "hasInstallScript": True,
                "resolved": "https://registry.npmjs.org/esbuild/-/esbuild-0.28.2.tgz",
                "integrity": "sha512-HKVLS8dvII+xoKW9kmqxbRKrnWEXfJJr/FZhhJmiqIB0e053QNYFqOBouTMO/k5sID4MvCiUCvv8b9M4h32wIA==",
            },
            "node_modules/@esbuild/win32-x64": {
                "version": "0.28.2", "optional": True,
                "resolved": "https://registry.npmjs.org/@esbuild/win32-x64/-/win32-x64-0.28.2.tgz",
                "integrity": "sha512-5ebpxr3nWMzrL/rnUI755Jkuee0bHL/Gq0WTF9lvcpv73wAp5eu8MfBUgWK9bhWvZjj7yX8etf/8tI8Ney695g==",
            },
        }}
        lock = json.dumps(lock_data).encode()
        (nested / "package-lock.json").write_bytes(lock)
        git(origin, "-c", "core.autocrlf=false", "add", name)
        git(origin, "commit", "-m", "Add nested npm project")
        (checkout / name).mkdir(parents=True)
        (checkout / name / "package-lock.json").write_bytes(b"dirty lockfile")
        captain = shift.start(self.api, self.charter, "nested-checks", config=self.config)["captain"]["id"]
        managed = environment.with_name(environment.name + ".phalanx-npm")
        published = managed / "projects" / "trainyobrain!make-10"

        def install(staging, *, timeout, node_directory):
            self.assertEqual(node_directory, node)
            manifest = json.loads((staging / "package.json").read_bytes())
            if manifest["name"] == "web":
                self.assertFalse(managed.exists())
                return
            self.assertEqual(manifest, {"name": "make-10"})
            self.assertEqual((staging / "package-lock.json").read_bytes(), lock)
            self.assertEqual((staging / vendor).read_bytes(), archive)
            self.assertFalse((staging.parent / "node_modules").exists())
            for package in lock_data["packages"]:
                directory = staging / package
                directory.mkdir(parents=True)
                (directory / "package.json").write_text("{}")
            (staging / "node_modules" / "@esbuild" / "win32-x64" / "esbuild.exe").write_bytes(b"binary")

        with mock.patch.object(prepared_checks, "_node_runtime", return_value="win32-x64-137") as runtime, \
             mock.patch.object(prepared_checks, "install_npm", side_effect=install) as npm:
            for _ in range(2):
                result = shift.wake(self.api, self.charter, captain, config=self.config)
                self.assertFalse(any(flag["kind"].startswith("checks_refresh_failed_")
                                     for flag in result["status"]["flags"]))
            self.assertEqual(npm.call_count, 2)
            self.assertTrue((managed / "node_modules").is_dir())
            self.assertEqual((published / "lock.sha256").read_text().strip(), hashlib.sha256(lock).hexdigest())
            runtime.assert_called_with(node)
            self.assertEqual(json.loads((managed / "managed-checks.json").read_bytes())["runtime"], "win32-x64-137")

            lock_data["packages"]["node_modules/fixture"]["integrity"] = "sha512-" + "A" * 86 + "=="
            (nested / "package-lock.json").write_text(json.dumps(lock_data), encoding="utf-8")
            git(origin, "commit", "-am", "Change only the nested lockfile")
            npm.side_effect = None
            result = shift.wake(self.api, self.charter, captain, config=self.config)
            self.assertTrue(any(f"{name}: A vendored npm tarball does not match" in flag["reason"]
                                for flag in result["status"]["flags"]))
            self.assertEqual(npm.call_count, 3)  # Root can stage, but the nested installer cannot run.
            self.assertEqual((published / "package-lock.json").read_bytes(), lock)

    def test_reviewed_origin_candidate_uses_a_separate_tree_and_rejects_moved_head(self):
        origin, checkout, environment = self._prepared_web()
        lock = b'{"lockfileVersion":3,"name":"candidate","packages":{}}\n'
        git(origin, "switch", "-c", "candidate")
        (origin / "package-lock.json").write_bytes(lock)
        git(origin, "-c", "core.autocrlf=false", "add", "package-lock.json")
        git(origin, "commit", "-m", "Pinned dependency input")
        head = git(origin, "rev-parse", "HEAD").strip()
        review = environment / "reviewed-candidate.json"
        review.write_text(json.dumps({"branch": "candidate", "head": head}), encoding="utf-8")
        (checkout / "package-lock.json").write_text("dirty", encoding="utf-8")
        base_stamp = (environment / "lock.sha256").read_bytes()

        def install(staging, *, timeout, node_directory):
            self.assertEqual((staging / "package-lock.json").read_bytes(), lock)

        mapping = self.config["repositories"]["web"]
        with mock.patch.object(prepared_checks, "install_npm", side_effect=install) as npm:
            self.assertTrue(prepared_checks._refresh(environment, origin.as_uri(), mapping, self.config["worktrees"]))
            git(origin, "commit", "--allow-empty", "-m", "Unreviewed head")
            with self.assertRaisesRegex(shift.ShiftError, "no longer matches its reviewed head"):
                prepared_checks._refresh(environment, origin.as_uri(), mapping, self.config["worktrees"])
            git(checkout, "config", f"url.{(checkout.parent / 'other-origin').as_uri()}.insteadOf",
                git(checkout, "config", "remote.origin.url"))
            with self.assertRaisesRegex(shift.ShiftError, "Cannot verify, fetch or read the registered origin"):
                prepared_checks._refresh(environment, origin.as_uri(), mapping, self.config["worktrees"])
            npm.assert_called_once()
        candidate = environment.with_name(environment.name + ".phalanx-npm-candidate")
        metadata = json.loads((candidate / "managed-checks.json").read_text())
        self.assertEqual(metadata["review"], {"branch": "candidate", "head": head})
        self.assertEqual((environment / "lock.sha256").read_bytes(), base_stamp)

    def test_refresh_failure_is_one_non_gating_flag_and_clears_after_recovery(self):
        origin, _, environment = self._prepared_web()
        before = (environment / "lock.sha256").read_bytes()
        captain = shift.start(self.api, self.charter, "checks-retry", config=self.config)["captain"]["id"]
        lockfile = origin / "package-lock.json"
        lockfile.write_text('{"lockfileVersion":3,"packages":{"node_modules/native":{"hasInstallScript":true}}}\n',
                            encoding="utf-8")
        git(origin, "commit", "-am", "Change lockfile")
        api = mock.Mock(wraps=self.api)
        with mock.patch("phalanx.prepared_checks.install_npm") as npm, \
             mock.patch("phalanx.prepared_checks._node_runtime", return_value="win32-x64-115"):
            for _ in range(2):
                wake = shift.wake(api, self.charter, captain, config=self.config)
                flags = [flag for flag in wake["status"]["flags"] if flag["kind"].startswith("checks_refresh_failed_")]
                self.assertEqual(len(flags), 1)
                self.assertIn("base lockfile requires lifecycle scripts", flags[0]["reason"])
                self.assertIn("later wake retries", flags[0]["recovery"])
                self.assertFalse(flags[0]["notify_owner"])
            npm.assert_not_called()
        self.assertEqual((environment / "lock.sha256").read_bytes(), before)
        self.assertTrue((environment / "node_modules" / "old").is_file())
        self.assertEqual(sum(call.args == ("/v1/flags",) and call.kwargs.get("method") == "PUT"
                             for call in api.call_args_list), 1)
        lockfile.write_text('{"lockfileVersion":3,"name":"next","packages":{}}\n', encoding="utf-8")
        git(origin, "commit", "-am", "Remove lifecycle-dependent package")
        item = self.item("web")
        with mock.patch("phalanx.prepared_checks.install_npm") as npm:
            pickup = shift.wake(api, self.charter, captain, config=self.config)
            self.assertIn(item["id"], pickup["status"]["pickup_candidates"])
            npm.assert_not_called()
            shift.launch(api, self.config, self.charter, captain, item["id"])
            heartbeat_api = mock.Mock(wraps=api)
            recovered = shift.heartbeat(heartbeat_api, self.charter, captain, config=self.config, focus=[item["id"]])
            self.assertEqual(heartbeat_api.call_args_list.count(mock.call("/v1/repositories")), 1)
            npm.assert_called_once()
        self.assertFalse(any(flag["kind"].startswith("checks_refresh_failed_")
                             for flag in recovered["flags"]))
        managed = environment.with_name(environment.name + ".phalanx-npm")
        self.assertNotEqual((managed / "lock.sha256").read_bytes(), before)

    def test_wake_returns_post_scout_status_without_staging_or_a_second_heartbeat(self):
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "second", "remote": "https://github.com/e/second.git"})[0], 200)
        charter = {**self.charter, "repositories": ["repo", "second"]}
        captain = shift.start(self.api, charter, "single-read-captain", config=self.config)["captain"]["id"]
        api = mock.Mock(wraps=self.api)

        def scout_needs_pickup(_api, _captain):
            return {"imported": self.item()["id"]}

        with (mock.patch("phalanx.issue_scout_client.scout", side_effect=scout_needs_pickup),
              mock.patch.object(shift_cli, "APIClient", return_value=mock.Mock(call=api)),
              mock.patch.object(shift_cli, "load_charter", return_value=charter)):
            result = self.shift_cli("wake", "--captain", captain)
        self.assertEqual(result.returncode, 0, result.stderr)
        wake = json.loads(result.stdout)

        self.assertEqual(wake["status"]["pickup_candidates"], [wake["issue_scout"]["imported"]])
        self.assertNotIn("status_reuses_scheduling_observation", wake)
        self.assertEqual(wake["launch_deficit"], 1)
        self.assertIn("--fill", wake["required_fill_action"])
        reads = [call.args[0] for call in api.call_args_list
                 if call.kwargs.get("body") is None and call.kwargs.get("method", "GET") == "GET"]
        self.assertEqual(reads.count("/v1/repositories"), 1)
        self.assertEqual([call.args[0] for call in api.call_args_list
                          if call.kwargs.get("method") == "PUT"], [f"/v1/captains/{captain}"])
        self.assertFalse(any("/briefing" in call.args[0] for call in api.call_args_list))
        with connect(self.database, mode="ro") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM captain_briefings WHERE captain_id=?", (captain,))
                             .fetchone()[0], 0)

    def test_scout_status_outage_does_not_block_eligible_pickup(self):
        captain = shift.start(self.api, self.charter, "scout-outage", config=self.config)["captain"]["id"]
        item = self.item()
        private_error = "synthetic private Scout response body"

        def unavailable(route, **options):
            if route == "/v1/issue-scout":
                raise APIError(private_error, 503, private_error)
            return self.api(route, **options)

        api = mock.Mock(side_effect=unavailable)
        for operation in ("wake", "status", "fill"):
            with self.subTest(operation=operation), mock.patch.object(
                    shift, "launch", return_value={"item_id": item["id"]}) as launch:
                api.reset_mock()
                if operation == "wake":
                    result = shift.wake(api, self.charter, captain, config=self.config)
                    observed = result["status"]
                    self.assertEqual(result["issue_scout"], observed["issue_scout"])
                    self.assertEqual(api.call_args_list.count(mock.call("/v1/issue-scout")), 1)
                elif operation == "status":
                    result = observed = shift.status(api, self.charter, captain)
                    self.assertEqual(api.call_args_list.count(mock.call("/v1/issue-scout")), 1)
                else:
                    result = shift.launch_fill(api, self.config, self.charter, captain)
                    self.assertEqual(result["launches"], [{"item_id": item["id"]}])
                    launch.assert_called_once()
                    self.assertEqual(launch.call_args.args[:5],
                                     (api, self.config, self.charter, captain, item["id"]))
                    self.assertEqual(api.call_args_list.count(mock.call("/v1/issue-scout")), 1)
                    self.assertEqual(result["issue_scout"]["observation_error"], "api")
                    self.assertIn("Retry the Scout status read", result["issue_scout"]["resume_trigger"])
                    self.assertNotIn(private_error, json.dumps(result))
                    continue
                launch.assert_not_called()
                self.assertEqual(observed["pickup_candidates"], [item["id"]])
                self.assertEqual(observed["launch_deficit"], 1)
                self.assertEqual(observed["issue_scout"]["state"], "failed")
                self.assertEqual(observed["issue_scout"]["observation_error"], "api")
                self.assertIn("Retry the Scout status read", observed["issue_scout"]["resume_trigger"])
                self.assertNotIn(private_error, json.dumps(result))
                self.assertFalse(any(call.args[0].endswith(("/writer", "/claim"))
                                     for call in api.call_args_list))

    def test_fill_does_not_pick_up_work_when_required_status_fails(self):
        captain = shift.start(self.api, self.charter, "capacity-outage", config=self.config)["captain"]["id"]
        self.item()

        def unavailable(route, **options):
            if route == "/v1/dispatch/settings":
                raise APIError("capacity unavailable", 503)
            return self.api(route, **options)

        with mock.patch.object(shift, "launch") as launch:
            with self.assertRaisesRegex(APIError, "capacity unavailable"):
                shift.launch_fill(unavailable, self.config, self.charter, captain)
            launch.assert_not_called()

    def test_read_only_wake_scouts_and_reports_no_writable_pickup_without_worktree_writes(self):
        self.config["workspace_read_only"] = True
        self.config.pop("session_workspace", None)
        self.config["runtime"] = "copilot-app"
        captain = shift.start(self.api, self.charter, "read-only", config=self.config)["captain"]["id"]
        item = self.item()
        with (mock.patch("phalanx.issue_scout_client.scout", wraps=shift_scout) as scout,
              mock.patch.object(shift, "refresh_prepared_checks") as refresh,
              mock.patch.object(shift, "observe_launch_eligibility") as observe):
            wake = shift.wake(self.api, self.charter, captain, config=self.config)
        scout.assert_called_once_with(self.api, captain)
        self.assertIsNone(wake["status"]["captain"]["pickup"]["repositories"][item["repository_id"]])
        refresh.assert_not_called()
        observe.assert_not_called()
        self.assertIn("read-only", wake["workspace_blocker"])
        self.assertEqual(wake["launch_deficit"], 0)
        self.assertIsNone(wake["required_fill_action"])
        decision, = [row["pickup"] for row in wake["status"]["items"] if row["item_id"] == item["id"]]
        self.assertFalse(decision["eligible"])
        self.assertIn("authorized writable Captain", decision["reason"])
        for arguments in (("launch", "--captain", captain, "--fill"),
                          ("archive-check", "--session", "child", "--by", "read-only", "--item", item["id"])):
            blocked = self.shift_cli(*arguments)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("authorized writable", blocked.stderr)
        checked = self.shift_cli("archive-check", "--read-only", "--session", "child",
                                 "--by", "read-only", "--item", item["id"])
        self.assertEqual(checked.returncode, 0, checked.stderr)
        result = json.loads(checked.stdout)
        self.assertFalse(result["can_archive"])
        self.assertIn("item worktree is absent", result["reason"])
        self.assertFalse(Path(self.config["worktrees"]).exists())

    def test_wake_respects_trust_block_recorded_during_scouting(self):
        captain = shift.start(self.api, self.charter, "concurrent-trust-block-captain")["captain"]["id"]
        self.item()

        def record_trust_block(_api, _captain):
            shift.heartbeat(self.api, self.charter, captain, config=self.config,
                            repository_blocks=[("repo", "needs trust approval")], include_launch=False)
            return {"state": "disabled"}

        with mock.patch("phalanx.issue_scout_client.scout", side_effect=record_trust_block):
            wake = shift.wake(self.api, self.charter, captain, config=self.config)
        self.assertEqual(wake["launch_deficit"], 0)
        self.assertEqual(wake["status"]["pickup_candidates"], [])
        self.assertEqual(wake["status"]["captain"]["pickup"]["repositories"]["repo"],
                         "Runtime blocked: needs trust approval")

    def test_launch_rechecks_checkout_after_wake(self):
        captain = shift.start(self.api, self.charter, "launch-checkout-captain")["captain"]["id"]
        item = self.item()
        wake = shift.wake(self.api, self.charter, captain, config=self.config)
        self.assertEqual(wake["status"]["pickup_candidates"], [item["id"]])
        # Launch verifies live Git state before writing a workspace.
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        git(checkout, "remote", "set-url", "origin", "https://example.test/wrong")
        with self.assertRaisesRegex(workspaces.WorkspaceError, "does not match"):
            shift.launch(self.api, self.config, self.charter, captain, item["id"])

    def test_wake_reads_all_pages_and_uses_the_post_scout_view(self):
        initial = shift.start(self.api, self.charter, "paginated-wake", config=self.config)["captain"]
        captain = initial["id"]
        self.item()
        listing = "/v1/operator/executions?kind=open&limit=100"
        routes = []
        scout_view = self.api("/v1/issue-scout")
        scout_view = {**scout_view, "settings": {**scout_view["settings"], "enabled": True},
                      "state": "running", "overdue": True, "last_completed_at": "2026-03-01T00:00:00Z"}

        def api(path, **options):
            routes.append(path)
            if path == listing:
                return {"items": [], "next_cursor": "next"}
            if path == listing + "&cursor=next":
                return self.api(listing)
            if path == "/v1/issue-scout":
                return {**scout_view, "state": "due"}
            if path == "/v1/issue-scout/claim":
                return {**scout_view, "claim": None, "blocked_reason": "test reason"}
            return self.api(path, **options)

        with mock.patch("phalanx.shift.socket.gethostname", return_value="workstation.office.example"):
            wake = shift.wake(api, self.charter, captain, config=self.config)
        self.assertEqual([path for path in routes if path.startswith(listing)],
                         [listing, listing + "&cursor=next"] * 2)
        self.assertEqual(routes.count("/v1/issue-scout"), 1)
        self.assertEqual(wake["captain"]["machine_name"], "workstation")
        self.assertIn("pickup candidates", wake["next_wake"]["reason"])
        self.assertEqual(wake["launch_deficit"], 1)
        self.assertEqual(wake["captain"]["wake_count"], initial["wake_count"] + 1)
        self.assertEqual(wake["captain"]["next_wake_seconds"], wake["next_wake"]["step_seconds"])
        self.assertEqual(len(wake["status"]["items"]), 1)
        self.assertEqual(wake["status"]["issue_scout"], scout_view)
        self.assertEqual(wake["issue_scout"]["blocked_reason"], "test reason")
        self.assertTrue(wake["issue_scout"]["overdue"])
        self.assertEqual(wake["issue_scout"]["last_completed_at"], scout_view["last_completed_at"])

    def test_wake_refreshes_after_scope_or_scout_changes_without_replaying_heartbeat(self):
        listing = "/v1/operator/executions?kind=open&limit=100"
        for scope_changed in (True, False):
            with self.subTest(scope_changed=scope_changed):
                initial_config = {**self.config, "repositories": {}} if scope_changed else self.config
                captain = shift.start(self.api, self.charter, f"refresh-{scope_changed}",
                                      config=initial_config)["captain"]["id"]
                api = mock.Mock(wraps=self.api)
                admitted = [self.item()["id"]] if scope_changed else []

                def scout(api, captain_id):
                    if not scope_changed:
                        admitted.append(self.item()["id"])
                    return api("/v1/issue-scout")

                with mock.patch("phalanx.issue_scout_client.scout", side_effect=scout):
                    wake = shift.wake(api, self.charter, captain, config=self.config)
                routes = [call.args[0] for call in api.call_args_list]
                self.assertEqual(routes.count(listing), 2)
                self.assertEqual(routes.count("/v1/flags"), 2)
                self.assertEqual(routes.count("/v1/issue-scout"), 1)
                self.assertEqual(sum(call.kwargs.get("method") == "PUT" for call in api.call_args_list), 1)
                self.assertIn(admitted[0], wake["status"]["pickup_candidates"])
                self.assertEqual(wake["captain"]["next_wake_seconds"], wake["next_wake"]["step_seconds"])

    def test_wake_picks_up_work_queued_before_the_heartbeat(self):
        captain = shift.start(self.api, self.charter, "concurrent-intake", config=self.config)["captain"]["id"]
        admitted = []

        def api(route, **options):
            if route == f"/v1/captains/{captain}" and options.get("method") == "PUT":
                admitted.append(self.item()["id"])
            return self.api(route, **options)

        wake = shift.wake(api, self.charter, captain, config=self.config)
        self.assertTrue(wake["next_wake"]["idle"])
        self.assertEqual(wake["status"]["pickup_candidates"], admitted)
        self.assertEqual(wake["launch_deficit"], 1)

    def test_wake_refreshes_when_captain_expires_during_listing(self):
        captain = shift.start(self.api, self.charter, "expiring-wake", config=self.config)["captain"]["id"]
        item = self.item()["id"]
        listing = "/v1/operator/executions?kind=open&limit=100"
        routes = []

        def api(route, **options):
            routes.append(route)
            if route == f"/v1/captains/{captain}" and not options:
                current = self.api(route)
                return {**current, "stale_at": current["heartbeat_at"]}
            if route == listing and routes.count(listing) == 1:
                page = self.api(route)
                return {**page, "items": [{**row, "pickup": None} for row in page["items"]]}
            return self.api(route, **options)

        wake = shift.wake(api, self.charter, captain, config=self.config)
        self.assertEqual(routes.count(listing), 2)
        self.assertIn(item, wake["status"]["pickup_candidates"])

    def test_retired_pickup_wait_resumes_through_versioned_reply_not_wake(self):
        captain = shift.start(self.api, self.charter, "covering-wake", config=self.config)["captain"]["id"]
        owner = APIClient(self.url, OWNER).call
        item = self.item()
        execution = item["execution"]
        version = execution["version"] + 1
        route = f"/v1/items/{item['id']}"
        reason = "Repository repo is outside every live Captain's charter scope, so no Captain will pick up this item."
        state = {**execution["state"], "status": "waiting_for_input",
                 "wait": {"reason": reason, "trigger": "owner reply"}}
        with write_transaction(self.database) as db:
            db.execute("UPDATE executions SET version=?,state_json=?,ready_since=NULL WHERE id=?",
                       (version, json.dumps(state), execution["id"]))
            db.execute("INSERT INTO transition_history "
                       "(execution_id,version,event,details_json,state_json,created_at) VALUES (?,?,?,?,?,?)",
                       (execution["id"], version, "uncovered", json.dumps({"question": {"prompt": reason}}),
                        json.dumps(state), execution["updated_at"]))
        with mock.patch.object(shift, "git", wraps=shift.git) as wake_git:
            wake = shift.wake(self.api, self.charter, captain, config=self.config)
        self.assertFalse(any("ls-remote" in call.args for call in wake_git.call_args_list))
        self.assertNotIn(item["id"], wake["status"]["pickup_candidates"])
        self.assertEqual(self.api(route)["execution"]["version"], version)

        owner(f"{route}/executions/{execution['id']}/reply", key="requeue-retired-pickup",
              body={"expected_version": version, "answer": "Resume normal repository pickup."})
        queued = self.api(route)["execution"]
        self.assertEqual(queued["id"], execution["id"])
        self.assertEqual(queued["state"]["status"], "queued")
        self.assertEqual(queued["state"]["stage"], execution["state"]["stage"])
        self.assertIsNone(queued["state"]["wait"])

    def test_real_open_writer_uses_material_wakes_and_bounded_periodic_audits(self):
        captain = shift.start(self.api, self.charter, "wake-gate-captain", config=self.config)["captain"]
        item = self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain["id"], item["id"])
        immediate = shift.next_wake(self.api, self.charter, captain)
        self.assertEqual(immediate["seconds"], 5 * 60)
        self.assertIn("writer confirmation pending", immediate["reason"])

        writer_route = (f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer")
        self.api(writer_route, body={"captain_id": captain["id"], "writer_id": launched["writer"]["id"],
                                     "session_id": "wake-gate-writer"}, method="PATCH")
        confirmed = shift.next_wake(self.api, self.charter, captain)
        self.assertEqual(confirmed["seconds"], 5 * 60)
        self.assertIn("writer confirmed", confirmed["reason"])
        shift.heartbeat(self.api, self.charter, captain["id"])
        current = self.api(f"/v1/captains/{captain['id']}")
        stale = (datetime.now(UTC) - timedelta(minutes=31)).isoformat()
        old_confirmation = (datetime.fromisoformat(stale) - timedelta(minutes=1)).isoformat()
        with write_transaction(self.database) as db:
            db.execute("UPDATE writers SET confirmed_at=?,last_progress_at=? WHERE id=?",
                       (old_confirmation, old_confirmation, launched["writer"]["id"]))
        current = {**current, "heartbeat_at": stale}
        periodic = shift.next_wake(self.api, self.charter, current)
        self.assertEqual(periodic["seconds"], shift.PERIODIC_AUDIT_SECONDS, periodic)
        self.assertTrue(periodic["periodic_audit_due"])
        self.assertFalse(periodic["actionable"])

    def test_activity_keeps_a_long_turn_live_without_consuming_wake_signals(self):
        captain = shift.start(self.api, self.charter, "long-turn", config=self.config)["captain"]
        captain_id = captain["id"]
        path = f"/v1/captains/{captain_id}"
        question_item = self.item()
        writer = shift.launch(self.api, self.config, self.charter, captain_id, question_item["id"])
        self.api(f"/v1/items/{question_item['id']}/executions/{writer['execution_id']}/writer",
                 body={"captain_id": captain_id, "writer_id": writer["writer"]["id"], "session_id": "asking"},
                 method="PATCH")
        base_url, token = credential(Path(writer["worktree"]))
        writer_api = APIClient(base_url, token).call
        wake = shift.wake(self.api, self.charter, captain_id, config=self.config)["captain"]
        old = (datetime.fromisoformat(wake["heartbeat_at"]) - timedelta(minutes=14)).isoformat()
        with write_transaction(self.database) as db:
            db.execute("UPDATE captains SET heartbeat_at=?,created_at=? WHERE id=?", (old, old, captain_id))
            db.execute("UPDATE request_receipts SET idempotency_key=? "
                       "WHERE scope='captain-wake' AND idempotency_key=?",
                       (f"{captain_id}@{old}", f"{captain_id}@{wake['heartbeat_at']}"))
            db.execute("UPDATE request_receipts SET response_json=? "
                       "WHERE scope='captain-wake-watermark' AND idempotency_key=?", (json.dumps(old), captain_id))
        before = self.api(path)
        binding = writer_api("/v1/writer")
        waiting = writer_api(f"/v1/items/{question_item['id']}/executions/{binding['id']}/result", body={
            "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
            "expected_version": binding["version"], "outcome": "needs_input",
            "question": {"prompt": "Which audience?", "options": ["Ops"], "proposed_default": "Ops",
                         "handoff": "Draft outline ready"},
        })
        self.api("/v1/flags", method="PUT", body={
            "kind": "review_wait", "item_id": question_item["id"], "execution_id": writer["execution_id"],
            "reason": "Awaiting independent review", "recovery": "Resume after reviewer responds",
        })
        pending = self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain_id, pending["id"])
        self.assertEqual(launched["item_id"], pending["id"])
        self.api(f"/v1/items/{pending['id']}/captain-actions",
                 body={"captain_id": captain_id, "action": "coordinated", "reason": "Waiting for native confirmation"})
        current = self.api(path)
        self.assertTrue(current["live"])
        self.assertFalse(current["stale"])
        self.assertGreater(datetime.fromisoformat(current["stale_at"]), datetime.fromisoformat(before["stale_at"]))
        self.assertGreater(datetime.fromisoformat(current["heartbeat_at"]), datetime.fromisoformat(old))
        beat = shift.heartbeat(self.api, self.charter, captain_id, include_launch=False)["captain"]
        self.assertEqual(beat["next_wake_seconds"], wake["next_wake_seconds"])
        for count in (wake["wake_count"] - 1, wake["wake_count"]):
            replay = self.api(path, method="PUT", body={
                "charter_revision": self.charter["revision"], "state": "active",
                "wake_count": count, "next_wake_seconds": wake["next_wake_seconds"],
            })
            self.assertEqual(replay["wake_at"], old)
        after = shift.wake(self.api, self.charter, captain_id, config=self.config)["next_wake"]
        self.assertEqual(after["step_seconds"], shift.WAKE_STEPS_SECONDS[0])
        self.assertTrue({"writer confirmation pending", "new questions", "new flags"}
                        .issubset(after["reason"].split(", ")), after)
        still_waiting = writer_api("/v1/writer")
        self.assertEqual(still_waiting["version"], waiting["version"])
        self.assertEqual(still_waiting["state"]["status"], "waiting_for_input")
        self.assertIsNone(still_waiting["last_reply"])

    def test_activity_does_not_hide_first_signals_before_a_recorded_wake(self):
        captain = shift.start(self.api, self.charter, "first-wake", config=self.config)["captain"]
        captain_id = captain["id"]
        old = (datetime.fromisoformat(captain["created_at"]) - timedelta(minutes=2)).isoformat()
        with write_transaction(self.database) as db:
            db.execute("UPDATE captains SET created_at=?,heartbeat_at=? WHERE id=?", (old, old, captain_id))
        item = self.item()
        shift.launch(self.api, self.config, self.charter, captain_id, item["id"])
        first = self.api(f"/v1/captains/{captain_id}")
        legacy = shift.heartbeat(self.api, self.charter, captain_id, next_wake_seconds=1800,
                                 include_launch=False)["captain"]
        for snapshot in (first, legacy):
            with self.subTest(schedule=snapshot["next_wake_seconds"]):
                self.assertGreater(datetime.fromisoformat(snapshot["heartbeat_at"]), datetime.fromisoformat(old))
                upcoming = shift.next_wake(self.api, self.charter, snapshot)
                self.assertEqual(upcoming["step_seconds"], shift.WAKE_STEPS_SECONDS[0], upcoming)
                self.assertIn("writer confirmation pending", upcoming["reason"])

    def test_overdue_development_wake_requires_investigation_until_stage_advances(self):
        captain = shift.start(self.api, self.charter, "investigation-captain", config=self.config)["captain"]
        item = self.item(target="checked_in")
        launched = shift.launch(self.api, self.config, self.charter, captain["id"], item["id"])
        base_url, token = credential(Path(launched["worktree"]))
        writer_api = APIClient(base_url, token).call
        binding = writer_api("/v1/writer")

        def set_age(minutes):
            with write_transaction(self.database) as db:
                db.execute("UPDATE attempts SET started_at=? WHERE execution_id=?",
                           ((datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(), binding["id"]))

        set_age(89)
        before = shift.wake(self.api, self.charter, captain["id"], config=self.config)
        self.assertEqual(before["next_wake"]["overdue_development_investigations"], [])

        set_age(91)
        first = shift.wake(self.api, self.charter, captain["id"], config=self.config)
        investigation, = first["next_wake"]["overdue_development_investigations"]
        self.assertEqual(investigation["execution_id"], binding["id"])
        self.assertIn("stage development", investigation["evidence"])
        self.assertIn("assessment needed", investigation["evidence"])
        self.api(f"/v1/items/{item['id']}/captain-actions", body={
            "captain_id": captain["id"], "action": "investigation",
            "reason": "Test X blocked for 91 minutes; writer isolates it; verify result on next wake"})
        writer_api("/v1/writer/progress", body={"note": "Still busy"})
        follow = shift.wake(self.api, self.charter, captain["id"], config=self.config)
        investigation, = follow["next_wake"]["overdue_development_investigations"]
        self.assertIn("Test X blocked", investigation["evidence"])
        self.assertIn("Still busy", investigation["evidence"])

        binding = writer_api("/v1/writer")
        writer_api(f"/v1/items/{item['id']}/executions/{binding['id']}/result", body={
            "attempt_id": binding["writer"]["attempt_id"], "stage": "development",
            "expected_version": binding["version"], "outcome": "succeeded", "candidate": "a" * 40})
        after = shift.wake(self.api, self.charter, captain["id"], config=self.config)
        self.assertEqual(after["next_wake"]["overdue_development_investigations"], [])
        self.assertTrue(any(flag["kind"] == "active_overdue" for flag in self.api("/v1/flags")["flags"]))

    def test_native_compaction_counter_is_optional_cumulative_and_independent_of_wakes(self):
        started = shift.start(self.api, self.charter, "native-session")["captain"]
        captain = started["id"]
        self.assertIsNone(started["compaction_count"])
        beat = shift.heartbeat(self.api, self.charter, captain, wake=True)
        self.assertIsNone(beat["captain"]["compaction_count"])
        beat = shift.heartbeat(self.api, self.charter, captain, compaction_count=0)
        self.assertEqual(beat["captain"]["compaction_count"], 0)
        self.assertEqual(beat["shift"]["handoff_due"], [])
        for count in (4, 4, 1, None):
            with self.subTest(count=count):
                beat = shift.heartbeat(self.api, self.charter, captain, compaction_count=count)
                self.assertEqual(beat["captain"]["compaction_count"], 4)
                self.assertEqual(beat["captain"]["wake_count"], 1)
                self.assertEqual(beat["shift"]["handoff_due"], [])
        for count, expected in ((5, 5), (5, 5), (None, 5), (6, 6), (4, 6), (None, 6)):
            with self.subTest(count=count, expected=expected):
                beat = shift.heartbeat(self.api, self.charter, captain, compaction_count=count)
                self.assertEqual(beat["captain"]["compaction_count"], expected)
                self.assertEqual(beat["shift"]["handoff_due"], [])
        ended = shift.heartbeat(self.api, self.charter, captain, state="ended")["captain"]
        self.assertEqual(ended["compaction_count"], 6)
        successor = shift.start(self.api, self.charter, "new-native-session", captain)["captain"]
        self.assertIsNone(successor["compaction_count"])
        self.assertEqual(shift.status(self.api, self.charter, captain)["captain"]["compaction_count"], 6)

    def test_heartbeat_rereads_elapsed_time_bound_without_resetting_registration_or_telemetry(self):
        captain = shift.start(self.api, self.charter, "native-session")["captain"]["id"]
        beat = shift.heartbeat(self.api, self.charter, captain, wake=True, compaction_count=100)
        self.assertEqual(beat["shift"]["handoff_due"], [])
        created_at = beat["captain"]["created_at"]
        Path(self.config["charter"]).write_text(CHARTER + "[shift]\nmax_hours = 1\n", encoding="utf-8")
        changed = load_charter(self.config)
        with mock.patch.object(shift, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(created_at) + timedelta(hours=1)
            beat = shift.heartbeat(self.api, changed, captain)
        self.assertEqual(beat["captain"]["compaction_count"], 100)
        self.assertEqual(beat["captain"]["wake_count"], 1)
        self.assertEqual(beat["captain"]["created_at"], created_at)
        self.assertEqual(beat["captain"]["charter_revision"], changed["revision"])
        self.assertEqual(beat["shift"]["handoff_due"], ["shift age reached 1 h"])

    def test_wake_uses_server_elapsed_age_not_the_client_clock(self):
        captain = shift.start(self.api, self.charter, "rotation-session")["captain"]["id"]
        created = datetime.now(UTC) - timedelta(hours=5)
        with write_transaction(self.database) as db:
            db.execute("UPDATE captains SET created_at=? WHERE id=?", (created.isoformat(), captain))

        with mock.patch.object(shift, "datetime", wraps=datetime) as clock:
            clock.now.return_value = created
            result = shift.wake(self.api, self.charter, captain, config=self.config)

        self.assertEqual(result["shift"]["handoff_due"], ["shift age reached 4 h"])

    def test_wake_reinforces_at_90_minutes_until_acknowledged_and_coalesces_missed_intervals(self):
        captain = shift.start(self.api, self.charter, "reinforced-session", config=self.config)["captain"]
        captain_id = captain["id"]
        first = shift.wake(self.api, self.charter, captain_id, config=self.config)
        self.assertEqual(first["captain"]["next_wake_seconds"], first["next_wake"]["step_seconds"])
        declared = datetime.fromisoformat(first["captain"]["heartbeat_at"]) + timedelta(
            seconds=max(15 * 60, first["next_wake"]["step_seconds"] + 10 * 60))
        self.assertEqual(datetime.fromisoformat(first["captain"]["stale_at"]), declared)
        self.assertFalse(first["reinforcement"]["due"])
        self.assertNotIn("workflow", first["reinforcement"])
        self.assertEqual(first["instructions"], shift.prompt("wake"))
        with write_transaction(self.database) as db:
            db.execute("UPDATE captains SET created_at=? WHERE id=?",
                       ((datetime.now(UTC) - timedelta(minutes=91)).isoformat(), captain_id))
        # A non-wake heartbeat must not consume the reminder.
        shift.heartbeat(self.api, self.charter, captain_id, config=self.config)
        due = shift.wake(self.api, self.charter, captain_id, config=self.config)
        self.assertTrue(due["reinforcement"]["due"])
        self.assertEqual(due["reinforcement"]["workflow"], shift.prompt("captain"))
        self.assertEqual(due["charter"], load_charter(self.config))
        self.assertEqual(due["reinforcement"]["acknowledgement_arguments"],
                         ["shift", "ack-reinforcement", "--captain", captain_id, "--interval", "1"])
        # Output lost after the heartbeat: replay still contains the workflow.
        again = shift.wake(self.api, self.charter, captain_id, config=self.config)
        self.assertEqual(again["reinforcement"], due["reinforcement"])
        route = f"/v1/captains/{captain_id}/reinforcement"
        self.assertEqual(self.request(route, RUNNER, {"interval": 2}, method="PUT")[0], 409)
        self.assertEqual(self.request(route, body={"interval": 1}, method="PUT")[0], 401)
        for invalid in (0, -1, True):
            self.assertEqual(self.request(route, RUNNER, {"interval": invalid}, method="PUT")[0], 422)
        ack = self.api(route, method="PUT", body={"interval": 1})
        self.assertFalse(ack["due"])
        self.assertEqual(self.api(route, method="PUT", body={"interval": 1}), ack)
        self.assertNotIn("workflow", shift.wake(self.api, self.charter, captain_id,
                                               config=self.config)["reinforcement"])
        with write_transaction(self.database) as db:
            db.execute("UPDATE captains SET created_at=? WHERE id=?",
                       ((datetime.now(UTC) - timedelta(minutes=361)).isoformat(), captain_id))
        pending = shift.wake(self.api, self.charter, captain_id, config=self.config)["reinforcement"]
        self.assertEqual((pending["interval"], pending["acknowledged_interval"], pending["due"]), (4, 1, True))
        self.assertTrue(self.api(route, method="PUT", body={"interval": 1})["due"])
        self.assertFalse(self.api(route, method="PUT", body={"interval": 4})["due"])
        # Simulate clock rollback by moving creation closer to the present.
        with write_transaction(self.database) as db:
            db.execute("UPDATE captains SET created_at=? WHERE id=?",
                       ((datetime.now(UTC) - timedelta(minutes=180)).isoformat(), captain_id))
        result = self.api(route, method="PUT", body={"interval": 4})
        self.assertEqual(result["acknowledged_interval"], 4)
        self.assertFalse(result["due"])

    def test_wake_fails_without_consuming_reinforcement_when_prompt_is_unreadable(self):
        api = mock.Mock(return_value={"id": "captain"})
        with mock.patch.object(shift, "prompt", side_effect=OSError("cannot read workflow")):
            with self.assertRaisesRegex(OSError, "cannot read workflow"):
                shift.wake(api, self.charter, "captain", config=self.config)
            api.assert_not_called()

    def test_outage_and_lost_heartbeat_reply_resume_same_stale_captain_and_writer(self):
        started = shift.start(self.api, self.charter, "outage-captain", config=self.config)["captain"]
        captain = started["id"]
        item = self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        writer = launched["writer"]
        # Repeated failed wakes neither register successors nor abandon the writer.
        unavailable = mock.Mock(side_effect=ConnectionError("shared API unavailable"))
        for _ in range(4):
            with self.assertRaisesRegex(ConnectionError, "shared API unavailable"):
                shift.wake(unavailable, self.charter, captain, config=self.config)
        self.assertTrue(all(call.args == (f"/v1/captains/{captain}",)
                            for call in unavailable.call_args_list))
        with write_transaction(self.database) as db:
            db.execute("UPDATE captains SET heartbeat_at=? WHERE id=?",
                       ((datetime.now(UTC) - timedelta(minutes=20)).isoformat(), captain))
        stale = shift.status(self.api, self.charter, captain)
        self.assertTrue(stale["captain"]["stale"])
        self.assertIsNone(self.api("/v1/captains/current")["captain"])
        for kind in ("captain_stale", "no_live_captain"):
            (warning,) = [flag for flag in stale["flags"] if flag["kind"] == kind]
            self.assertIn("same available Captain", warning["recovery"])
            self.assertIn("native", warning["recovery"])

        def lose_reply(route, **options):
            result = self.api(route, **options)
            if options.get("method") == "PUT":
                raise ConnectionError("heartbeat saved but reply lost")
            return result

        with self.assertRaisesRegex(ConnectionError, "reply lost"):
            shift.wake(lose_reply, self.charter, captain, config=self.config)
        recovered = shift.wake(self.api, self.charter, captain, config=self.config)
        self.assertEqual(recovered["captain"]["id"], captain)
        self.assertEqual(recovered["captain"]["session_ref"], started["session_ref"])
        self.assertEqual(recovered["captain"]["created_at"], started["created_at"])
        self.assertEqual(recovered["captain"]["state"], "active")
        self.assertTrue(recovered["captain"]["live"])
        self.assertEqual(recovered["captain"]["successors"], [])
        self.assertEqual(self.api("/v1/captains/current")["captain"]["id"], captain)
        replay = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        self.assertEqual(replay["writer"]["id"], writer["id"])
        self.assertEqual(replay["writer"]["nonce"], writer["nonce"])
        self.assertEqual(replay["writer"]["attempt_id"], writer["attempt_id"])
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM captains").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM writers").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 1)


class ShiftPickupTest(ShiftFixture, unittest.TestCase):
    def test_failed_readiness_and_missing_registration_are_retried(self):
        captain = shift.start(self.api, self.charter, "retry-captain")["captain"]["id"]
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        remote = workspaces.git(checkout, "remote", "get-url", "origin").strip()
        git(checkout, "remote", "set-url", "origin", "https://example.test/wrong")
        first = shift.heartbeat(self.api, self.charter, captain, config=self.config)
        self.assertIn("Checkout blocked:", first["captain"]["pickup"]["repositories"]["repo"])
        git(checkout, "remote", "set-url", "origin", remote)
        recovered = shift.heartbeat(self.api, self.charter, captain, config=self.config)
        self.assertIsNone(recovered["captain"]["pickup"]["repositories"]["repo"])
        charter = {**self.charter, "repositories": ["new"]}
        config = {**self.config, "repositories": {"new": self.config["repositories"]["repo"]}}
        first = shift.pickup_scope(self.api, charter, config)
        self.assertNotIn("new", first["repositories"])
        self.assertEqual(self.request("/v1/repositories", OWNER, {"id": "new", "remote": remote})[0], 200)
        self.assertIsNone(shift.pickup_scope(self.api, charter, config)["repositories"]["new"])

    def test_normal_intake_enters_real_captain_discovery_without_named_charter_ids(self):
        charter = {**self.charter, "repositories": []}
        captain = shift.start(self.api, charter, "intake-captain", config=self.config)["captain"]["id"]
        item = self.item()
        missing = self.item("other")
        status = shift.status(self.api, self.charter, captain)
        self.assertEqual(status["pickup_candidates"], [item["id"]])
        entries = {row["item_id"]: row for row in status["items"]}
        self.assertTrue(entries[item["id"]]["pickup"]["eligible"])
        self.assertEqual(entries[missing["id"]]["pickup"]["code"], "repository_blocked")
        board = self.api(f"/v1/operator/items/{item['id']}")["item"]
        self.assertEqual(board["pickup"], entries[item["id"]]["pickup"])
        self.assertEqual(board["next_action"], "A Captain starts this item's writer")
        self.assertEqual(board["dispatch"], {"position": 1, "of": 1})
        self.assertIn("number 1 of 1 in pickup order", board["next_step"]["summary"])
        other_config = {**self.config, "repositories": {}}
        wrong = shift.start(self.api, charter, "wrong-runner", config=other_config)["captain"]["id"]
        self.assertEqual(shift.status(self.api, charter, wrong)["pickup_candidates"], [])
        with self.assertRaisesRegex(shift.ShiftError, "no checkout mapping on this runner"):
            shift.launch(self.api, other_config, charter, wrong, item["id"])
        self.assertEqual(self.request("/v1/items", OWNER, {
            "repository_id": "not-registered", "goal": "Never picked up"})[0], 404)
        code, dashboard = self.request("/operator/api/items", OWNER, {
            "repository_id": "repo", "goal": "Dashboard intake", "target": "report"},
            headers={"Origin": self.url, "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(code, 201, dashboard)
        self.assertIn(dashboard["id"], shift.status(self.api, self.charter, captain)["pickup_candidates"])
        with write_transaction(self.database) as db:
            db.execute("UPDATE executions SET ready_since=0 WHERE item_id=?", (item["id"],))
        overdue = [flag for flag in self.api("/v1/flags")["flags"] if flag["item_id"] == item["id"]]
        self.assertEqual([flag["kind"] for flag in overdue], ["captain_idle_with_work"])
        launched = shift.launch(self.api, self.config, charter, captain, status["pickup_candidates"][0])
        self.assertEqual(launched["status"], "running")
        self.assertFalse(any(flag["item_id"] == item["id"] for flag in self.api("/v1/flags")["flags"]))
        with self.assertRaisesRegex(shift.ShiftError, "no checkout mapping"):
            shift.launch(self.api, self.config, charter, captain, missing["id"])

    def test_pickup_reasons_preserve_pause_dependencies_capacity_and_lane_holds(self):
        captain = shift.start(self.api, self.charter, "policy-captain", config=self.config)["captain"]["id"]
        first = self.item()
        dependent = self.item(dependencies=[{"upstream_id": first["id"], "milestone": "report"}])

        def decision(item, code, reason, wait_reason=None):
            board = self.api(f"/v1/operator/items/{item['id']}")["item"]
            status = shift.status(self.api, self.charter, captain)
            discovery = next(row for row in status["items"] if row["item_id"] == item["id"])
            self.assertEqual(board["pickup"], discovery["pickup"])
            self.assertEqual(board["wait_reason"], discovery["wait_reason"])
            self.assertEqual(board["pickup"]["code"], code)
            self.assertIn(reason, board["pickup"]["reason"])
            self.assertIn(wait_reason or reason, board["wait_reason"])
            self.assertNotIn(item["id"], status["pickup_candidates"])
            with self.assertRaisesRegex(shift.ShiftError, reason):
                shift.launch(self.api, self.config, self.charter, captain, item["id"])

        decision(dependent, "dependency", first["id"], "Waiting for Write the report to store its report")
        self.assertEqual(self.request("/v1/dispatch/settings", OWNER, {"paused": True}, method="PUT")[0], 200)
        decision(first, "paused", "Dispatch is paused")
        self.assertEqual(self.request("/v1/dispatch/settings", OWNER, {"paused": False}, method="PUT")[0], 200)
        reason = f"Lane serialized behind {dependent['id']}: owner requires ordered publication"
        self.api(f"/v1/items/{first['id']}/captain-actions",
                 body={"captain_id": captain, "action": "held", "reason": reason})
        decision(first, "held", "Lane serialized behind")
        self.api(f"/v1/items/{first['id']}/captain-actions",
                 body={"captain_id": captain, "action": "released", "reason": "Owner cleared lane order"})
        self.assertEqual(self.request("/v1/dispatch/settings", OWNER,
                                     {"max_building_writers": 1, "max_writers": 2}, method="PUT")[0], 200)
        shift.launch(self.api, self.config, self.charter, captain, first["id"])
        queued = self.item()
        decision(queued, "capacity", "Building capacity exhausted")
        self.assertEqual(self.request("/v1/dispatch/settings", OWNER, {"max_writers": 1}, method="PUT")[0], 200)
        decision(queued, "capacity", "Total capacity exhausted")

    @mock.patch.object(shift.codex_threads, "readiness", return_value={"blocker": None})
    def test_scoped_pause_follows_the_captain_runtime_and_account(self, _readiness):
        config = {**self.config, "runtime": "codex", "account": "funded"}
        captain = shift.start(self.api, self.charter, "scoped-captain", config=config)["captain"]
        self.assertEqual((captain["pickup"]["runtime"], captain["pickup"]["account"]), ("codex", "funded"))
        item = self.item()
        env = {"PHALANX_OWNER_TOKEN": OWNER, "PHALANX_API_URL": self.url}
        paused = run_cli(["dispatch", "pause", "--runtime", "codex", "--account", "funded",
                          "--reason", "Codex quota exhausted"], env=env)
        self.assertEqual(paused.returncode, 0, paused.stderr)
        self.assertEqual(json.loads(paused.stdout)["paused_scopes"][0]["account"], "funded")
        status = shift.status(self.api, self.charter, captain["id"])
        self.assertNotIn(item["id"], status["pickup_candidates"])
        self.assertEqual([row["runtime"] for row in status["dispatch_paused_scopes"]], ["codex"])
        with self.assertRaisesRegex(shift.ShiftError, "Codex quota exhausted"):
            shift.launch(self.api, config, self.charter, captain["id"], item["id"])
        # The heartbeat keeps the declared scope; another account of the runtime is unaffected.
        shift.heartbeat(self.api, self.charter, captain["id"], config={**config, "account": "other"})
        self.assertIn(item["id"], shift.status(self.api, self.charter, captain["id"])["pickup_candidates"])
        shift.heartbeat(self.api, self.charter, captain["id"], config=config)
        resumed = run_cli(["dispatch", "resume", "--runtime", "codex", "--account", "funded"], env=env)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["paused_scopes"], [])
        self.assertEqual(shift.launch(self.api, config, self.charter, captain["id"], item["id"])["status"], "running")
        refused = run_cli(["dispatch", "pause", "--runtime", "codex"], env=env)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("HTTP 422", refused.stderr)
        self.assertIn('"pause_scope","reason"', refused.stderr)

    def test_quota_reports_follow_the_captain_scope_and_owner_threshold(self):
        config = {**self.config, "runtime": "copilot-cli", "account": "team"}
        captain = shift.start(self.api, self.charter, "quota-captain", config=config)["captain"]["id"]
        item = self.item()
        env = {"PHALANX_OWNER_TOKEN": OWNER, "PHALANX_API_URL": self.url}
        for percent, expected in (("10", 10), ("0", None), ("10", 10)):
            result = run_cli(["dispatch", "quota-threshold", percent], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["quota_pause_percent"], expected)
        self.assertNotEqual(run_cli(["dispatch", "quota-threshold", "100"], env=env).returncode, 0)

        def report(**source):
            args = {"captain": captain, "codex_app_server": False, "codex_rate_limits": None,
                    "copilot_quota": None, "unavailable": None, **source}
            return shift_cli._quota_command(self.api, config, mock.Mock(**args))

        recorded = Path(__file__).resolve().parent / "quota-fixtures" / "copilot-account-get-quota.json"
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # A saved result is dated by its file time, so a freshly written copy is a fresh observation.
        fixture = Path(directory.name) / "quota.json"
        fixture.write_bytes(recorded.read_bytes())
        saved = report(copilot_quota=fixture)
        self.assertFalse(saved["stale"])
        self.assertEqual((saved["runtime"], saved["account"]), ("copilot-cli", "team"))
        self.assertIn("premium_interactions has 5% remaining", saved["applied_pause"])
        status = shift.status(self.api, self.charter, captain)
        self.assertNotIn(item["id"], status["pickup_candidates"])
        self.assertEqual(status["quota_pause_percent"], 10)
        self.assertEqual([(row["runtime"], row["snapshot"]["source"]) for row in status["dispatch_quotas"]],
                         [("copilot-cli", "copilot_sdk_account_get_quota")])
        unavailable = report(unavailable="No supported quota source in this runtime")
        self.assertEqual((unavailable["snapshot"]["provider"], unavailable["snapshot"]["status"]),
                         ("github-copilot", "unavailable"))
        self.assertEqual(unavailable["applied_pause"], saved["applied_pause"])
        self.assertEqual([row["account"] for row in shift.status(self.api, self.charter)["dispatch_paused_scopes"]],
                         ["team"])
        # An old saved file reports its own capture time, which is older than the stored observation.
        old = datetime.now(UTC).timestamp() - 7200
        os.utime(fixture, (old, old))
        with self.assertRaisesRegex(APIError, "newer quota observation"):
            report(copilot_quota=fixture)

    def test_pickup_prioritizes_later_urgent_intake_and_preserves_fifo_within_priority(self):
        captain = shift.start(self.api, self.charter, "priority-captain", config=self.config)["captain"]["id"]
        low = self.item(priority="low")
        normal = self.item()
        urgent = self.item(priority="urgent")
        later = self.item()
        status = shift.status(self.api, self.charter, captain)
        self.assertEqual(status["pickup_candidates"], [urgent["id"], normal["id"], later["id"], low["id"]])
        launched = shift.launch(self.api, self.config, self.charter, captain, status["pickup_candidates"][0])
        self.assertEqual(launched["item_id"], urgent["id"])
        self.assertEqual(launched["status"], "running")
        self.assertEqual(self.api(f"/v1/items/{normal['id']}")["execution"]["state"]["status"], "queued")

    def test_fill_reserves_priority_batch_to_building_cap_and_reports_obligation(self):
        captain = shift.start(self.api, self.charter, "fill-captain", config=self.config)["captain"]["id"]
        self.request("/v1/dispatch/settings", OWNER,
                     {"max_building_writers": 2, "max_writers": 4}, method="PUT")
        normal, urgent, later = self.item(), self.item(priority="urgent"), self.item()
        self.item("other")
        beat = shift.heartbeat(self.api, self.charter, captain, config=self.config)
        self.assertEqual(beat["launch_deficit"], 2)
        self.assertIn("--fill", beat["required_fill_action"])
        wake = shift.wake(self.api, self.charter, captain, config=self.config)
        self.assertEqual(wake["launch_deficit"], 2)
        self.assertEqual(wake["required_fill_action"], beat["required_fill_action"])
        flags = self.api("/v1/flags")["flags"]
        self.assertEqual({flag["item_id"] for flag in flags if flag["kind"] == "idle_capacity_with_queued_work"},
                         {normal["id"], urgent["id"], later["id"]})
        filled = self.shift_cli("launch", "--captain", captain, "--fill",
                                "--independent-final-head-review", "--charter-revision", self.charter["revision"])
        self.assertEqual(filled.returncode, 0, filled.stderr)
        result = json.loads(filled.stdout)
        self.assertEqual(result["errors"], [])
        self.assertEqual([row["item_id"] for row in result["launches"]], [urgent["id"], normal["id"]])
        for row in result["launches"]:
            self.assertTrue(row["session_name"])
            self.assertIn(row["session_identity"]["writer_nonce"], row["kickoff"])
            self.assertIn('"independent_final_head_review": "required"', row["kickoff"])
        status = shift.status(self.api, self.charter, captain)
        self.assertEqual((status["building_writers"], status["active_writers"], status["launch_deficit"]), (2, 2, 0))
        self.assertIsNone(status["required_fill_action"])
        self.assertEqual(shift.launch_fill(self.api, self.config, self.charter, captain)["launches"], [])
        self.assertFalse(any(flag["kind"] == "idle_capacity_with_queued_work"
                             for flag in self.api("/v1/flags")["flags"]))

    def test_pickup_checkpoint_refills_during_a_long_turn_without_another_wake(self):
        captain = shift.start(self.api, self.charter, "checkpoint-captain", config=self.config)["captain"]["id"]
        settings = "/v1/dispatch/settings"
        self.request(settings, OWNER, {"max_building_writers": 1, "max_writers": 2}, method="PUT")
        wake = shift.wake(self.api, self.charter, captain, config=self.config)["captain"]

        def checkpoint(deficit):
            status = self.shift_cli("status", "--captain", captain)
            self.assertEqual(status.returncode, 0, status.stderr)
            observed = json.loads(status.stdout)
            for key in ("wake_at", "wake_count", "next_wake_seconds"):
                self.assertEqual(observed["captain"][key], wake[key])
            self.assertEqual(observed["launch_deficit"], deficit)
            return observed

        first = self.item(target="checked_in")
        checkpoint(1)
        launch, = shift.launch_fill(self.api, self.config, self.charter, captain)["launches"]
        self.assertEqual(launch["item_id"], first["id"])
        second = self.item()
        observed = checkpoint(0)
        writer = launch["writer"]
        self.assertIn(writer["id"], [intent["writer_id"] for intent in observed["captain"]["open_intents"]])

        # The interrupted turn finds the reservation and replays the same intent, not another writer.
        replay = shift.launch(self.api, self.config, self.charter, captain, first["id"])
        self.assertEqual(replay["writer"]["id"], writer["id"])
        self.assertEqual(replay["session_identity"]["writer_nonce"], launch["session_identity"]["writer_nonce"])
        route = f"/v1/items/{first['id']}/executions/{launch['execution_id']}/writer"
        self.api(route, body={"captain_id": captain, "writer_id": writer["id"],
                              "session_id": "checkpoint-writer"}, method="PATCH")
        base_url, token = credential(Path(launch["worktree"]))
        writer_api = APIClient(base_url, token).call
        result_route = route.removesuffix("/writer") + "/result"
        candidate = "a" * 40
        for stage, evidence in (("development", {"candidate": candidate}),
                                ("self_review", {"reviewed_candidate": candidate, "review_notes": "Reviewed"})):
            binding = writer_api("/v1/writer")
            self.assertEqual(binding["state"]["stage"], stage)
            writer_api(result_route, body={"attempt_id": binding["writer"]["attempt_id"], "stage": stage,
                                           "expected_version": binding["version"], "outcome": "succeeded",
                                           **evidence})
            if stage == "development":
                writer_api("/v1/writer/attempt", method="POST")

        delivery = writer_api("/v1/writer")["writer"]
        self.assertIsNone(delivery["ended_at"])
        self.assertFalse(delivery["building"])
        checkpoint(1)
        self.request(settings, OWNER, {"paused": True}, method="PUT")
        checkpoint(0)
        self.assertEqual(shift.launch_fill(self.api, self.config, self.charter, captain)["launches"], [])
        self.request(settings, OWNER, {"paused": False}, method="PUT")
        checkpoint(1)
        filled, = shift.launch_fill(self.api, self.config, self.charter, captain)["launches"]
        self.assertEqual(filled["item_id"], second["id"])
        checkpoint(0)

    def test_wake_names_launch_stalls_across_two_wakes_and_clears_them(self):
        captain = shift.start(self.api, self.charter, "stall-captain", config=self.config)["captain"]["id"]
        self.request("/v1/dispatch/settings", OWNER, {"max_building_writers": 3, "max_writers": 3}, method="PUT")
        first, withdrawn = self.item(), self.item()
        self.assertEqual(shift.wake(self.api, self.charter, captain, config=self.config)["launch_stalls"], [])

        stalls = shift.wake(self.api, self.charter, captain, config=self.config)["launch_stalls"]
        self.assertEqual([stall["item_id"] for stall in stalls], [first["id"], withdrawn["id"]])
        for stall in stalls:
            self.assertTrue(stall["reason"].startswith("Launch stall: eligible for"), stall)
            self.assertIn(f"--item {stall['item_id']}", stall["required_action"])
            self.assertGreaterEqual(stall["age_seconds"], 0)
        self.request("/v1/dispatch/settings", OWNER, {"max_building_writers": 1, "max_writers": 1}, method="PUT")
        stalls = shift.wake(self.api, self.charter, captain, config=self.config)["launch_stalls"]
        self.assertEqual([stall["item_id"] for stall in stalls], [first["id"]])
        self.request("/v1/dispatch/settings", OWNER, {"max_building_writers": 3, "max_writers": 3}, method="PUT")

        launched = shift.launch(self.api, self.config, self.charter, captain, withdrawn["id"])
        route = f"/v1/items/{withdrawn['id']}/executions/{launched['execution_id']}/writer"
        self.api(route + "/withdraw", body={"captain_id": captain, "writer_id": launched["writer"]["id"],
                                            "reason": "never launched"})
        status = shift.status(self.api, self.charter, captain)
        self.assertIn(withdrawn["id"], status["pickup_candidates"])
        ended_at = self.api(f"/v1/operator/items/{withdrawn['id']}")["item"]["writer"]["ended_at"]
        entry = next(row for row in status["items"] if row["item_id"] == withdrawn["id"])
        self.assertEqual(entry["eligible_since"], ended_at)
        stalls = shift.wake(self.api, self.charter, captain, config=self.config)["launch_stalls"]
        self.assertEqual([stall["item_id"] for stall in stalls], [first["id"]])

        self.api(f"/v1/items/{first['id']}/captain-actions",
                 body={"captain_id": captain, "action": "held", "reason": "Explicit sequence prerequisite"})
        stalls = shift.wake(self.api, self.charter, captain, config=self.config)["launch_stalls"]
        self.assertEqual([(stall["item_id"], stall["eligible_since"]) for stall in stalls],
                         [(withdrawn["id"], ended_at)])
        shift.launch(self.api, self.config, self.charter, captain, withdrawn["id"])
        self.assertEqual(shift.wake(self.api, self.charter, captain, config=self.config)["launch_stalls"], [])

    def test_launch_stall_needs_two_consecutive_eligible_wakes_after_an_interruption(self):
        captain = shift.start(self.api, self.charter, "restart-captain", config=self.config)["captain"]["id"]
        settings = "/v1/dispatch/settings"
        self.request(settings, OWNER, {"max_building_writers": 1, "max_writers": 1}, method="PUT")
        queued, later = self.item(), self.item()

        def stalls():
            return [stall["item_id"] for stall in
                    shift.wake(self.api, self.charter, captain, config=self.config)["launch_stalls"]]

        self.assertEqual(stalls(), [])
        self.assertEqual(stalls(), [queued["id"]])
        # Unpause: the first eligible wake only starts the observation.
        self.request(settings, OWNER, {"paused": True}, method="PUT")
        self.assertEqual(stalls(), [])
        self.request(settings, OWNER, {"paused": False}, method="PUT")
        self.assertEqual(stalls(), [])
        self.assertEqual(stalls(), [queued["id"]])
        # Hold release.
        self.api(f"/v1/items/{queued['id']}/captain-actions",
                 body={"captain_id": captain, "action": "held", "reason": "Explicit sequence prerequisite"})
        self.assertEqual(stalls(), [])
        self.assertEqual(stalls(), [later["id"]])
        self.api(f"/v1/items/{queued['id']}/captain-actions",
                 body={"captain_id": captain, "action": "released", "reason": "Prerequisite landed"})
        self.assertEqual(stalls(), [])
        self.assertEqual(stalls(), [queued["id"]])
        # Freed capacity: `later` waited beyond the cap, so its first eligible wake isn't a stall.
        self.request(settings, OWNER, {"max_building_writers": 2, "max_writers": 2}, method="PUT")
        self.assertEqual(stalls(), [queued["id"]])
        self.assertEqual(stalls(), [queued["id"], later["id"]])

    def test_fill_honors_total_cap_and_paused_or_held_pickup(self):
        captain = shift.start(self.api, self.charter, "total-fill-captain", config=self.config)["captain"]["id"]
        self.request("/v1/dispatch/settings", OWNER,
                     {"max_building_writers": 3, "max_writers": 3}, method="PUT")
        first = self.item()
        writer = shift.launch(self.api, self.config, self.charter, captain, first["id"])["writer"]
        with write_transaction(self.database) as db:
            db.execute("UPDATE writers SET building=0 WHERE id=?", (writer["id"],))
        items = [self.item() for _ in range(3)]
        self.api(f"/v1/items/{items[0]['id']}/captain-actions",
                 body={"captain_id": captain, "action": "held", "reason": "Explicit sequence prerequisite"})
        self.request("/v1/dispatch/settings", OWNER, {"paused": True}, method="PUT")
        self.assertEqual(shift.launch_fill(self.api, self.config, self.charter, captain)["launches"], [])
        self.assertFalse(any(flag["kind"] == "idle_capacity_with_queued_work"
                             for flag in self.api("/v1/flags")["flags"]))
        self.request("/v1/dispatch/settings", OWNER, {"paused": False}, method="PUT")
        filled = shift.launch_fill(self.api, self.config, self.charter, captain)
        self.assertEqual([row["item_id"] for row in filled["launches"]], [item["id"] for item in items[1:]])
        status = shift.status(self.api, self.charter, captain)
        self.assertEqual((status["active_writers"], status["building_writers"], status["launch_deficit"]), (3, 2, 0))

    def test_pickup_reports_mapping_and_persistent_runtime_trust_blocks(self):
        captain = shift.start(self.api, self.charter, "readiness-captain", config=self.config)["captain"]["id"]
        item = self.item()
        shift.heartbeat(self.api, self.charter, captain, config=self.config,
                        repository_blocks=[("repo", "Owner trust approval required for shared workspace")])
        shift.heartbeat(self.api, self.charter, captain, config=self.config)
        board = self.api(f"/v1/operator/items/{item['id']}")["item"]
        self.assertEqual(board["pickup"]["code"], "repository_blocked")
        self.assertIn("Owner trust approval required", board["wait_reason"])
        with self.assertRaisesRegex(shift.ShiftError, "Owner trust approval required"):
            shift.launch(self.api, self.config, self.charter, captain, item["id"])
        shift.heartbeat(self.api, self.charter, captain, config=self.config, repository_ready=["repo"])
        self.assertIn(item["id"], shift.status(self.api, self.charter, captain)["pickup_candidates"])
        config = {**self.config, "repositories": {}}
        shift.heartbeat(self.api, self.charter, captain, config=config)
        board = self.api(f"/v1/operator/items/{item['id']}")["item"]
        self.assertEqual(board["pickup"]["code"], "repository_blocked")
        self.assertIn("no checkout mapping", board["wait_reason"])
        mapping = self.config["repositories"]["repo"]
        no_clone = {**self.config, "repositories": {"repo": {
            **mapping, "checkout": str(Path(mapping["checkout"]).with_name("not-cloned"))}}}
        shift.heartbeat(self.api, self.charter, captain, config=no_clone)
        pickup = self.api(f"/v1/operator/items/{item['id']}")["item"]["pickup"]
        self.assertEqual(pickup["code"], "repository_blocked")
        self.assertIn("not-cloned", pickup["reason"])
        self.assertIn("phalanx onboard", pickup["trigger"])

    def test_pickup_scope_expires_with_authority_and_never_guesses_a_changed_charter(self):
        captain = shift.start(self.api, self.charter, "scope-captain", config=self.config)["captain"]["id"]
        item = self.item()
        route = f"/v1/captains/{captain}"
        self.api(route, body={"charter_revision": self.charter["revision"], "wake_count": 1,
                              "state": "active"}, method="PUT")
        self.assertIn(item["id"], shift.status(self.api, self.charter, captain)["pickup_candidates"])
        self.api(route, body={"charter_revision": "a-changed-charter-hash", "wake_count": 2,
                              "state": "active"}, method="PUT")
        board = self.api(f"/v1/operator/items/{item['id']}")["item"]
        self.assertEqual(board["pickup"]["code"], "uninitialized")
        shift.heartbeat(self.api, self.charter, captain, config=self.config)
        self.assertIn(item["id"], shift.status(self.api, self.charter, captain)["pickup_candidates"])
        with write_transaction(self.database) as db:
            db.execute("UPDATE captains SET heartbeat_at=? WHERE id=?",
                       ((datetime.now(UTC) - timedelta(minutes=16)).isoformat(), captain))
        board = self.api(f"/v1/operator/items/{item['id']}")["item"]
        self.assertEqual(board["pickup"]["code"], "no_captain")

    def test_captain_reference_records_host_without_rewriting_legacy_identities(self):
        native = "12345678-1234-1234-1234-123456789abc"
        for runtime, prefix in (("copilot-app", "ghapp://sessions/"), ("codex", "codex://threads/"),
                                ("unknown", "")):
            with self.subTest(runtime=runtime):
                captain = shift.start(self.api, self.charter, native, runtime=runtime)["captain"]
                self.assertEqual(captain["session_ref"], prefix + native)
                self.assertEqual(captain["session_availability"], "unverified")
                heartbeat = shift.heartbeat(self.api, self.charter, captain["id"],
                    sessions=[{"id": native, "name": "Captain [phx]", "availability": "present"}])
                self.assertEqual(heartbeat["captain"]["session_availability"], "present")
                flags = self.api("/v1/flags")["flags"]
                self.assertFalse(any(flag["kind"] == "orphan_session" for flag in flags))
                archived = self.api("/v1/session-archives?session_id=" + native)
                self.assertTrue(archived["active"])
        preserved = shift.start(self.api, self.charter, "legacy-opaque")["captain"]
        self.assertEqual(preserved["session_ref"], "legacy-opaque")

    def test_new_host_reference_does_not_reuse_an_ended_legacy_captain(self):
        native = "abcdefab-1234-1234-1234-123456789abc"
        ended = shift.start(self.api, self.charter, native)["captain"]
        shift.heartbeat(self.api, self.charter, ended["id"], state="ended")
        fresh = shift.start(self.api, self.charter, native, runtime="copilot-app")["captain"]
        self.assertNotEqual(fresh["id"], ended["id"])
        self.assertEqual(fresh["state"], "active")
        self.assertEqual(shift.heartbeat(self.api, self.charter, fresh["id"], wake=True)["captain"]["wake_count"], 1)

    def test_withdraw_reports_provider_exhaustion_and_pauses_only_its_runtime(self):
        captain = shift.start(self.api, self.charter, "exhaust-captain", config=self.config)["captain"]["id"]
        item = self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        writer = launched["writer"]
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        self.api(route, body={"captain_id": captain, "writer_id": writer["id"], "session_id": "s-quota"}, method="PATCH")
        args = SimpleNamespace(captain=captain, item=item["id"], execution=launched["execution_id"],
                               writer=writer["id"], reason="native session.error", stopped=False,
                               exhaustion_signal="session_error_type:quota",
                               exhaustion_evidence="You have exceeded your premium request quota",
                               resume_at="2099-01-01T00:00:00Z")
        with self.assertRaisesRegex(shift.ShiftError, "--stopped"):
            shift_cli._withdraw_command(self.api, args)
        args.stopped = True
        invalid = SimpleNamespace(**{**vars(args), "exhaustion_signal": "",
                                     "exhaustion_evidence": None, "resume_at": None})
        with self.assertRaisesRegex(APIError, "HTTP 422"):
            shift_cli._withdraw_command(self.api, invalid)
        ended = shift_cli._withdraw_command(self.api, args)
        self.assertIsNotNone(ended["writer"]["ended_at"])
        self.assertEqual((ended["state"]["stage"], ended["state"]["status"]), ("report_drafting", "queued"))
        self.assertEqual(shift.status(self.api, self.charter)["dispatch_paused_scopes"], [{
            "runtime": "any-runtime", "account": "", "paused_at": mock.ANY,
            "resume_at": "2099-01-01T00:00:00.000000+00:00",
            "reason": f"Provider exhaustion (session_error_type:quota) reported by Captain {captain} for writer "
                      f"{writer['id']}: You have exceeded your premium request quota"}])
        with self.assertRaisesRegex(shift.ShiftError, "paused for runtime any-runtime until"):
            shift.launch(self.api, self.config, self.charter, captain, item["id"])

    def test_charter_and_heartbeats_do_not_restore_a_stale_limit(self):
        charter = self.charter
        captain = shift.start(self.api, charter, "chat", config=self.config)["captain"]["id"]
        self.assertEqual(shift.status(self.api, charter)["max_writers"], 10)
        self.request("/v1/dispatch/settings", OWNER, {"max_writers": 2, "max_building_writers": 2}, method="PUT")
        shift.heartbeat(self.api, charter, captain, wake=True)
        shift.launch(self.api, self.config, charter, captain, self.item()["id"])
        shift.launch(self.api, self.config, charter, captain, self.item()["id"])
        with self.assertRaisesRegex(ValueError, "max_writers=2"):
            shift.launch(self.api, self.config, charter, captain, self.item()["id"])
        status = shift.status(self.api, charter)
        self.assertEqual((status["max_writers"], status["active_writers"]), (2, 2))
