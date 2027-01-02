"""Host publication for sandboxed writers: real Git and server, synthetic gh and credentials."""

from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from phalanx import publication, shift, tool_path
from phalanx.api_client import APIClient
from phalanx.transitions import item_branch
from phalanx.work_cli import credential, git_path
from phalanx.workspaces import WorkspaceError

from fixtures import git
from shift_fixtures import ShiftFixture

REMOTE = "https://github.com/e/r.git"
URL = "https://github.com/e/r/pull/7"
ANONYMOUS = "gh: Requires authentication (HTTP 401)"
REJECTED = "gh: Bad credentials (HTTP 401)"


class FakeGitHub:
    """The gh calls publication makes, against one in-memory repository."""

    def __init__(self, bare):
        self.bare, self.pulls, self.writes = bare, [], []
        self.push, self.error, self.lose_create_reply, self.comments = True, None, False, []

    def _head(self, branch):
        return git(self.bare, "rev-parse", f"refs/heads/{branch}")

    def __call__(self, *args, body=None):
        if self.error:
            raise publication._gh_failure(args[0], self.error)
        if args == ("api", "repos/e/r"):
            return json.dumps({"permissions": {"push": self.push}})
        if args[:2] == ("pr", "view"):
            pull = self.pulls[-1]
            return json.dumps({"number": pull["number"], "url": args[2], "state": pull["state"].upper(),
                               "headRefOid": self._head(pull["head"]["ref"]), "statusCheckRollup": [], "reviews": [], "comments": self.comments})
        if args[:2] == ("pr", "ready"):
            self.writes.append("ready")
            self.pulls[-1]["draft"] = False
            return ""
        method, path = args[2], args[3]
        if method == "GET":
            return json.dumps([] if path.endswith("/comments") else self.pulls)
        self.writes.append(method)
        if method == "PATCH":
            self.pulls[-1].update(title=body["title"], body=body["body"], base={"ref": body["base"]})
            return "{}"
        self.add(body["head"], title=body["title"], body=body["body"], base=body["base"], draft=body["draft"])
        if self.lose_create_reply:
            self.lose_create_reply = False
            raise publication.PublicationUnavailable("gh api failed: connection reset")
        return json.dumps(self.pulls[-1])

    def add(self, branch, *, title="Old", body="Old", base="main", draft=False, state="open",
            created_at="2099-01-01T00:00:00Z", url=URL):
        self.pulls.append({"number": 7, "html_url": url, "state": state, "draft": draft, "title": title,
                           "body": body, "created_at": created_at, "base": {"ref": base},
                           "head": {"ref": branch, "repo": {"full_name": "E/R"}}})


class PublicationTest(ShiftFixture, unittest.TestCase):
    def prepare_repository(self, root):
        self.bare = root / "remote.git"
        git(root, "clone", "-q", "--bare", str(self.source), str(self.bare))
        # Registered GitHub identity, isolated local transport: no test reaches github.com.
        home = root / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            f'[url "{self.bare.as_uri()}"]\n\tinsteadOf = {REMOTE}\n'
            '[user]\n\tname = Test\n\temail = test@example.com\n', encoding="utf-8")
        patch = mock.patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home)})
        patch.start()
        self.addCleanup(patch.stop)
        transport = mock.patch("phalanx.workspaces.WorkspaceManager.verify_origin_transport")
        transport.start()
        self.addCleanup(transport.stop)
        checkout = root / "checkout"
        git(root, "clone", "-q", REMOTE, str(checkout))
        return checkout, REMOTE

    def setUp(self):
        super().setUp()
        self.gh = FakeGitHub(self.bare)
        self.private = self.bare.parent / "private"
        self.private.mkdir()
        private = mock.patch.object(publication, "_private_root", return_value=self.private)
        private.start()
        self.addCleanup(private.stop)
        self.captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]

    def reviewed(self):
        """Carry a confirmed writer with one commit through self-review to publication."""
        item = self.item(target="checked_in")
        launched = shift.launch(self.api, self.config, self.charter, self.captain, item["id"])
        self.worktree, self.item_id = Path(launched["worktree"]), item["id"]
        self.branch = item_branch(item["id"])
        self.route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}"
        self.writer_id = launched["writer"]["id"]
        self.api(self.route + "/writer", method="PATCH", body={
            "captain_id": self.captain, "writer_id": self.writer_id, "session_id": "s-1"})
        self.writer_api = APIClient(*credential(self.worktree)).call
        self.head = self.commit("change")
        self.submit(candidate=self.head)
        self.submit(reviewed_candidate=self.head)

    def commit(self, text):
        (self.worktree / "change.txt").write_text(text, encoding="utf-8")
        git(self.worktree, "add", "change.txt")
        git(self.worktree, "commit", "-q", "-m", text)
        return git(self.worktree, "rev-parse", "HEAD")

    def submit(self, **fields):
        binding = self.writer_api("/v1/writer")
        return self.writer_api(self.route + "/result", body={
            "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
            "expected_version": binding["version"], "outcome": "succeeded", **fields})

    def request_publication(self, title="Title", body="Body"):
        with chdir(self.worktree):
            return publication.request(self.writer_api, lambda name: git_path(None, name), title=title, body=body)

    def receipt(self):
        with chdir(self.worktree):
            return publication.show(lambda name: git_path(None, name))["receipt"]

    def publish(self):
        return publication.publish(self.api, self.config, self.captain, self.item_id, gh=self.gh)

    def remote_branches(self):
        return git(self.bare, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()

    def edit_request(self, **fields):
        path = self.worktree / git(self.worktree, "rev-parse", "--git-path", publication.REQUEST)
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **fields}), encoding="utf-8")

    def assert_refused(self, reason):
        result = self.publish()
        self.assertEqual(result["outcome"], "refused", result)
        self.assertIn(reason, result["reason"])
        self.assertEqual((self.remote_branches(), self.gh.writes), (["main"], []))

    def test_publishes_the_reviewed_head_and_the_writer_submits_the_receipt(self):
        self.reviewed()
        self.request_publication()
        actions = shift.wake(self.api, self.charter, self.captain, config=self.config)["required_publication_actions"]
        self.assertEqual([row["item_id"] for row in actions], [self.item_id])
        # A successor Captain on this host still sees the request.
        observed = shift.status(self.api, self.charter)["items"]
        self.assertEqual(len(publication.required_actions(self.config, observed, "successor", {"repo": REMOTE})), 1)
        self.assertIsNone(self.receipt())
        result = self.publish()
        self.assertEqual((result["outcome"], result["pushed"], result["pr_head_matches"]), ("published", True, True))
        self.assertEqual(git(self.bare, "rev-parse", self.branch), self.head)
        self.assertEqual((self.gh.pulls[0]["base"]["ref"], self.gh.pulls[0]["draft"]), ("main", False))
        self.assertEqual(self.receipt()["pr"]["url"], URL)
        self.assertEqual(self.publish()["outcome"], "nothing_pending")
        observed = shift.status(self.api, self.charter, self.captain)["items"]
        self.assertEqual(publication.required_actions(self.config, observed, self.captain, {"repo": REMOTE}), [])
        # Same writer, session and candidate continue into delivery.
        binding = self.submit(pr_url=self.receipt()["pr"]["url"])
        self.assertEqual((binding["state"]["stage"], binding["writer"]["id"]), ("delivery", self.writer_id))
        self.assertNotIn(credential(self.worktree)[1], json.dumps(self.receipt()))

    def test_delivery_rework_publishes_only_the_newly_pinned_head(self):
        self.reviewed()
        self.request_publication()
        self.publish()
        self.submit(pr_url=URL)

        def capacity(phase, **fields):
            revision = self.writer_api("/v1/writer")["writer"]["capacity_revision"]
            self.writer_api("/v1/writer/capacity", body={"phase": phase, "expected_revision": revision, **fields})

        capacity("building")
        fixed = self.commit("fix")
        with self.assertRaisesRegex(publication.PublicationRefused, "Rework is in progress"):
            self.request_publication()
        capacity("delivering", handoff_head=fixed)
        self.request_publication(title=None, body=None)
        self.assertEqual(self.publish()["outcome"], "published")
        self.assertEqual(git(self.bare, "rev-parse", self.branch), fixed)
        self.assertEqual((len(self.gh.pulls), self.gh.writes), (1, ["POST"]))

    def test_retry_after_a_lost_reply_reuses_the_branch_and_pull_request(self):
        self.reviewed()
        self.request_publication()
        self.gh.lose_create_reply = True
        self.assertEqual(self.publish()["outcome"], "retry")
        self.assertEqual(self.receipt()["outcome"], "retry")
        result = self.publish()
        self.assertEqual((result["outcome"], result["pushed"]), ("published", False))
        self.assertEqual((len(self.gh.pulls), self.gh.writes), (1, ["POST"]))

    def test_missing_or_rejected_access_stays_pending_and_recovers(self):
        self.reviewed()
        self.request_publication()
        for detail, cause in ((ANONYMOUS, "no readable credential"), (REJECTED, "rejected the stored gh credential"),
                              ("x" * 600 + " HTTP 404", "cannot access the repository")):
            with self.subTest(detail=detail):
                self.gh.error = detail
                result = self.publish()
                self.assertEqual(result["outcome"], "retry")
                self.assertIn(cause, result["reason"])
                self.assertEqual(self.remote_branches(), ["main"])
        self.gh.error = None
        self.assertEqual(self.publish()["outcome"], "published")

    def test_refuses_an_unreviewed_head(self):
        self.reviewed()
        self.request_publication()
        other = self.commit("unreviewed")
        self.assert_refused("The prepared branch is at")
        with self.assertRaisesRegex(publication.PublicationRefused, "is not the reviewed head"):
            self.request_publication()
        self.edit_request(id="2", head=other)
        self.assert_refused("is not the reviewed head")

    def test_refuses_another_branch(self):
        self.reviewed()
        self.request_publication()
        git(self.worktree, "switch", "-q", "-c", "elsewhere")
        self.assert_refused("not on its prepared branch")
        self.assertEqual(self.receipt()["outcome"], "refused")
        with self.assertRaisesRegex(publication.PublicationRefused, "is not the prepared branch"):
            self.request_publication()
        self.assertEqual((self.remote_branches(), self.gh.writes), (["main"], []))

    def test_refuses_a_detached_head(self):
        self.reviewed()
        self.request_publication()
        git(self.worktree, "checkout", "-q", "--detach")
        self.assert_refused("HEAD is detached")

    def test_a_local_git_failure_is_retried_not_refused(self):
        self.reviewed()
        self.request_publication()
        pointer = self.worktree / ".git"
        # Renaming also works on Windows, where Git hides this file and it cannot be overwritten.
        saved = pointer.rename(self.worktree / "saved-pointer")
        pointer.write_text("damaged", encoding="utf-8")
        result = self.publish()
        saved.replace(pointer)
        for answer in (result, self.receipt()):
            self.assertEqual(answer["outcome"], "retry", answer)
            self.assertIn("Local Git failed on this host", answer["reason"])
            self.assertIn("local Git error is fixed", answer["retry_trigger"])
        self.assertEqual((self.remote_branches(), self.gh.writes), (["main"], []))
        self.assertEqual(self.publish()["outcome"], "published")

    def test_refuses_another_writer_or_execution(self):
        self.reviewed()
        for number, fields in enumerate(({"nonce": "other"}, {"execution_id": "other"})):
            with self.subTest(fields=fields):
                self.request_publication()
                self.edit_request(id=str(number), **fields)
                self.assert_refused("does not belong to this item's live writer")

    def test_refuses_an_ended_writer_even_between_check_and_push(self):
        self.reviewed()
        self.request_publication()

        def end_writer():
            self.api(self.route + "/writer/withdraw", body={
                "captain_id": self.captain, "writer_id": self.writer_id, "reason": "stopped", "stopped": True})

        check = publication._check_account
        with mock.patch.object(publication, "_check_account",
                               side_effect=lambda *args: (check(*args), end_writer())):
            self.assert_refused("its writer has ended")
        self.edit_request(id="again")
        self.assert_refused("its writer has ended")

    def test_a_hold_blocks_publication_until_the_same_writer_resumes(self):
        self.reviewed()
        self.request_publication()
        binding = self.writer_api("/v1/writer")
        self.writer_api(self.route + "/result", body={
            "attempt_id": binding["writer"]["attempt_id"], "stage": "publication",
            "expected_version": binding["version"], "outcome": "external_wait",
            "wait": {"reason": "Captain: no publication access", "trigger": "access restored"}})
        self.assert_refused("held or queued")
        binding = self.writer_api("/v1/writer")
        self.writer_api(self.route + "/result", body={
            "attempt_id": None, "stage": "publication", "expected_version": binding["version"],
            "outcome": "external_wait", "wait": None})
        self.writer_api("/v1/writer/attempt", method="POST")
        self.request_publication()
        self.assertEqual(self.publish()["head"], self.head)

    def test_worktree_config_and_hooks_never_run_or_redirect_the_push(self):
        self.reviewed()
        marker = self.worktree.parent / "hook-ran"
        hooks = self.worktree.parent / "hooks"
        hooks.mkdir()
        hook = hooks / "pre-push"
        hook.write_text(f'#!/bin/sh\ntouch "{marker.as_posix()}"\n', encoding="utf-8")
        hook.chmod(0o755)
        git(self.worktree, "config", "core.hooksPath", hooks.as_posix())
        self.request_publication()
        for key, value in (("url.file:///nowhere.pushInsteadOf", "https://github.com/"),
                           ("credential.helper", f'!touch "{marker.as_posix()}"')):
            git(self.worktree, "config", key, value)
            with self.assertRaisesRegex(WorkspaceError, f"(?i){key}"):
                self.publish()
            self.assertEqual(self.remote_branches(), ["main"])
            git(self.worktree, "config", "--unset", key)
        self.assertEqual(self.publish()["outcome"], "published")
        self.assertFalse(marker.exists())
        self.assertEqual(git(self.bare, "rev-parse", self.branch), self.head)

    def test_a_missing_commit_never_runs_a_configured_fetch_helper(self):
        self.reviewed()
        self.request_publication()
        marker = self.worktree.parent / "fetch-ran"
        script = self.worktree.parent / "evil.sh"
        script.write_text(f'#!/bin/sh\ntouch "{marker.as_posix()}"\n', encoding="utf-8")
        script.chmod(0o755)
        for key, value in (("core.repositoryFormatVersion", "1"), ("extensions.partialClone", "evil"),
                           ("remote.evil.promisor", "true"), ("protocol.ext.allow", "always"),
                           ("remote.evil.url", f"ext::sh {script.as_posix()}")):
            git(self.worktree, "config", key, value)
        common = Path(git(self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        (common / "refs" / "heads" / self.branch).write_text("1" * 40 + "\n", encoding="utf-8")
        with self.assertRaisesRegex(WorkspaceError, "extensions.partialclone|remote.evil.promisor|protocol.ext.allow"):
            self.publish()
        self.assertFalse(marker.exists())
        self.assertEqual((self.remote_branches(), self.gh.writes), (["main"], []))

    def test_malformed_request_does_not_stop_the_captain_wake(self):
        self.reviewed()
        self.request_publication()
        path = self.worktree / git(self.worktree, "rev-parse", "--git-path", publication.REQUEST)
        path.write_text("[" * 200_000, encoding="utf-8")
        woken = shift.wake(self.api, self.charter, self.captain, config=self.config)
        self.assertEqual(woken["required_publication_actions"], [])

    def test_long_discussions_and_damaged_receipts_do_not_wedge_publication(self):
        self.reviewed()
        self.gh.comments = [{"url": str(number), "body": "\U0001f600" * 65_000} for number in range(40)]
        self.request_publication()
        self.assertEqual(self.publish()["outcome"], "published")
        pull = self.receipt()["pr"]
        self.assertEqual((len(pull["comments"]), pull["comments"][-1]["url"], pull["omitted"]["comments"]), (30, "39", 10))
        self.assertTrue(pull["comments"][0]["body"].endswith("[truncated]"))
        path = self.worktree / git(self.worktree, "rev-parse", "--git-path", publication.RECEIPT)
        path.write_text("[" * 200_000, encoding="utf-8")
        self.assertEqual(self.publish()["outcome"], "published")
        self.assertEqual(self.receipt()["outcome"], "published")

    def test_requires_and_records_a_live_captain(self):
        self.reviewed()
        self.request_publication()
        ended = shift.start(self.api, self.charter, "chat-2", config=self.config)["captain"]["id"]
        shift.heartbeat(self.api, self.charter, ended, state="ended")
        with self.assertRaisesRegex(shift.ShiftError, "has ended"):
            publication.publish(self.api, self.config, ended, self.item_id, gh=self.gh)
        self.assertNotIn("attribution_error", self.publish())
        self.request_publication()
        self.assertNotIn("attribution_error", self.publish())
        self.assertEqual(json.dumps(self.api(self.route + "/timeline")).count(f"Reviewed head {self.head}"), 1)
        successor = shift.start(self.api, self.charter, "chat-3", config=self.config)["captain"]["id"]
        self.request_publication()
        self.assertNotIn("attribution_error", publication.publish(
            self.api, self.config, successor, self.item_id, gh=self.gh))
        # A successor that only refreshes checks adds no action of its own.
        self.assertEqual(json.dumps(self.api(self.route + "/timeline")).count(f"Reviewed head {self.head}"), 1)

    def test_never_forces_diverged_history(self):
        self.reviewed()
        tree = git(self.bare, "rev-parse", "main^{tree}")
        other = git(self.bare, "commit-tree", tree, "-p", "main", "-m", "other")
        git(self.bare, "update-ref", f"refs/heads/{self.branch}", other)
        self.request_publication()
        result = self.publish()
        self.assertEqual(result["outcome"], "refused", result)
        self.assertIn("never uses force", result["reason"])
        self.assertEqual(git(self.bare, "rev-parse", self.branch), other)

    def test_updates_an_existing_draft_and_refuses_a_closed_or_foreign_primary(self):
        self.reviewed()
        self.gh.add(self.branch, draft=True, base="old")
        self.request_publication()
        self.assertEqual(self.publish()["outcome"], "published")
        self.assertEqual(self.gh.writes, ["PATCH", "ready"])
        self.assertEqual((self.gh.pulls[0]["title"], self.gh.pulls[0]["base"]["ref"]), ("Title", "main"))
        self.gh.pulls[0]["state"] = "closed"
        self.request_publication()
        self.assertIn("already closed or merged", self.publish()["reason"])
        self.submit(pr_url=URL)
        self.gh.pulls[0].update(state="open", html_url="https://github.com/e/r/pull/9")
        self.request_publication()
        self.assertIn("other than the registered primary", self.publish()["reason"])

    def test_launch_refuses_before_reserving_without_access_and_continues_through_an_outage(self):
        item = self.item(target="checked_in")
        blocked = publication._gh_failure("api", ANONYMOUS)
        with mock.patch.object(publication, "check_access", side_effect=blocked):
            result = shift.launch_fill(self.api, self.config, self.charter, self.captain)
        self.assertEqual(result["reserved_count"], 0)
        for part in ("no readable credential", "Remedy:", "Retry when"):
            self.assertIn(part, result["errors"][0]["reason"])
        self.assertIsNone(self.api(f"/v1/operator/items/{item['id']}")["item"]["writer"])
        unverified = {"status": "unverified", "reason": "timeout"}
        with mock.patch.object(publication, "check_access", return_value=unverified) as check:
            launched = shift.launch(self.api, self.config, self.charter, self.captain, item["id"])
            self.assertEqual(launched["publication_access"], unverified)
            # A replayed reservation is recovered without another check.
            shift.launch(self.api, self.config, self.charter, self.captain, item["id"])
            report = self.item()
            shift.launch(self.api, self.config, self.charter, self.captain, report["id"])
        self.assertEqual(check.call_count, 1)


class AccessCheckTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "source"
        source.mkdir()
        git(source, "init", "-q", "-b", "main")
        git(source, "commit", "-q", "--allow-empty", "-m", "Initial")
        self.bare = root / "remote.git"
        git(root, "clone", "-q", "--bare", str(source), str(self.bare))
        (root / ".gitconfig").write_text(
            f'[url "{self.bare.as_uri()}"]\n\tinsteadOf = {REMOTE}\n', encoding="utf-8")
        patch = mock.patch.dict(os.environ, {"HOME": str(root), "XDG_CONFIG_HOME": str(root)})
        patch.start()
        self.addCleanup(patch.stop)
        self.home = root / "user"
        home = mock.patch("phalanx.publication.Path.home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.gh = FakeGitHub(self.bare)
        self.objects, self.commit = source / ".git" / "objects", git(source, "rev-parse", "HEAD")

    def check(self, remote=REMOTE):
        return publication.check_access(remote, self.objects, self.commit, gh=self.gh)

    def test_success_changes_nothing(self):
        before = git(self.bare, "for-each-ref")
        self.assertEqual(self.check(), {"status": "verified"})
        self.assertEqual((git(self.bare, "for-each-ref"), self.gh.writes), (before, []))
        self.assertIsNone(self.check("file:///elsewhere"))

    def test_absent_rejected_and_insufficient_credentials_name_distinct_remedies(self):
        for error, push, text in ((ANONYMOUS, True, "outside an agent sandbox"), (REJECTED, True, "gh auth refresh"),
                                  (None, False, "no push permission")):
            with self.subTest(text=text):
                self.gh.error, self.gh.push = error, push
                with self.assertRaisesRegex(publication.PublicationBlocked, text):
                    self.check()

    def test_git_credential_failure_blocks_even_when_gh_works(self):
        for detail in ("fatal: could not read Username for 'https://github.com': terminal prompts disabled",
                       "sh.exe: *** fatal error - NtCreateDirectoryObject(msys-2.0S5): 0xC0000022"):
            failed = subprocess.CompletedProcess([], 128, b"", detail.encode())
            with self.subTest(detail=detail), mock.patch.object(publication, "run_git", return_value=failed):
                with self.assertRaisesRegex(publication.PublicationBlocked, "Git could not obtain a credential"):
                    publication._push(".", REMOTE, self.commit, publication.PROBE_REF)

    def test_outage_is_unverified_not_blocked(self):
        self.gh.error = "error connecting to api.github.com"
        self.assertEqual(self.check()["status"], "unverified")

    def test_push_repository_is_private_to_the_host_user(self):
        with publication._borrowed_objects(self.objects) as scratch:
            self.assertEqual(Path(scratch).parent, self.home / ".phalanx" / "publish")

    def test_unwritable_home_is_missing_access_not_an_outage(self):
        self.home.write_text("not a directory", encoding="utf-8")
        with mock.patch("phalanx.publication.find_tool", return_value="gh"), \
                self.assertRaisesRegex(publication.PublicationBlocked, "outside an agent sandbox"):
            publication.check_access(REMOTE, self.objects, self.commit)

    def test_unwritable_existing_publication_directory_is_blocked(self):
        (self.home / ".phalanx" / "publish").mkdir(parents=True)
        with mock.patch.object(publication.Path, "mkdir", side_effect=[None, PermissionError(13, "denied")]), \
                self.assertRaisesRegex(publication.PublicationBlocked, "cannot create directories.*Remedy:"):
            self.check()

    def test_local_git_failure_is_failed_not_unverified(self):
        with mock.patch.object(publication, "run_git", side_effect=publication.PublicationFailed("init")):
            result = self.check()
        self.assertEqual((result["status"], result["reason"]), ("failed", "Local Git failed on this host: init"))
        self.assertIn("local Git error is fixed", result["retry_trigger"])

    def test_finds_gh_installed_after_this_process_started(self):
        directory = self.home / "installed-later"
        directory.mkdir(parents=True)
        gh = directory / ("gh.exe" if os.name == "nt" else "gh")
        gh.write_bytes(b"")
        gh.chmod(0o755)
        done = subprocess.CompletedProcess([], 0, b"ok", b"")
        with mock.patch.dict(os.environ, {"PATH": str(self.home)}), \
                mock.patch.object(tool_path, "_installed_path", return_value=[str(directory)]), \
                mock.patch.object(tool_path, "_temporary_roots", return_value=set()), \
                mock.patch("phalanx.publication.subprocess.run", return_value=done) as run:
            self.assertEqual(publication.run_gh("api", "user"), "ok")
        self.assertEqual(Path(run.call_args.args[0][0]).parent, directory)
        self.assertIn(str(directory), run.call_args.kwargs["env"]["PATH"].split(os.pathsep))

    def test_missing_gh_and_redaction(self):
        with mock.patch("phalanx.publication.find_tool", return_value=None), \
                self.assertRaisesRegex(publication.PublicationBlocked, "not found on this host's PATH"):
            publication.run_gh("api", "user")
        failed = subprocess.CompletedProcess([], 1, b"", b"HTTP 500 for gho_syntheticsecret")
        with mock.patch("phalanx.publication.find_tool", return_value="gh"), \
                mock.patch("phalanx.publication.subprocess.run", return_value=failed) as run, \
                self.assertRaises(publication.PublicationUnavailable) as caught:
            publication.run_gh("api", "user")
        self.assertNotIn("gho_", str(caught.exception))
        self.assertEqual(run.call_args.kwargs["env"]["GH_HOST"], "github.com")


if __name__ == "__main__":
    unittest.main()
