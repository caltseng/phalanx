from argparse import ArgumentParser
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from phalanx.flaky import (
    FLAG_PREFIX, Ledger, check_test_id, classify, execution_signals, flag_kind, parse_signal,
    quarantine_flags, run_evidence, signal_text, sync_flags, validate_registry,
)
from phalanx.github import CommitChecks
from phalanx.github_checks import CheckCollection
from phalanx.reconciler import Reconciler
from phalanx.transitions import item_branch
from phalanx.validation import CheckKind, GateResult, GateState
from phalanx.work_cli import check_failure, configure_work_parser

from fixtures import git
from reconciler_fixtures import FakeGitHub, pull_request

HEAD, TIP = "a" * 40, "d" * 40
NOW = datetime.now(UTC)
PR = "https://github.com/example/repo/pull/7"


def run(run_id, conclusion, sha=HEAD, name="ci", minutes=0):
    return {"id": run_id, "name": name, "head_sha": sha, "status": "completed", "conclusion": conclusion,
            "html_url": f"https://github.com/example/repo/runs/{run_id}",
            "completed_at": (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")}


class FakeAPI:
    def __init__(self, executions=()):
        self.executions = list(executions)
        self.flags = {}
        self.writes = []

    def call(self, route, body=None, *, method=None, key=None):
        if route == "/v1/repositories":
            return [{"id": "repo", "remote": "https://github.com/example/repo"}]
        if route.startswith("/v1/operator/executions?"):
            return {"items": self.executions if "kind=open" in route else [], "next_cursor": None}
        if route.endswith("/issue-closures"):
            return {"items": [], "next_cursor": None}
        if route.endswith("/heartbeat"):
            return {}
        if route.endswith("/github-observation"):
            return {"recorded": True, "local_checks_recorded": True}
        if route == "/v1/flags" and method == "PUT":
            self.writes.append(("put", body["kind"]))
            self.flags[body["kind"]] = {**body, "source": "stored"}
            return self.flags[body["kind"]]
        if route == "/v1/flags":
            return {"flags": list(self.flags.values())}
        if route == "/v1/flags/clear":
            self.writes.append(("clear", body["kind"]))
            return {"cleared": self.flags.pop(body["kind"], None) is not None}
        raise AssertionError(f"Unexpected API call: {route}")


class ClassificationTest(unittest.TestCase):
    def test_paths_need_an_attested_complete_set(self):
        for paths in ([], ["tests/test_globe.py"], ["scripts/check-types.ts"]):
            for attested in (False, True):
                with self.subTest(paths=paths, attested=attested):
                    result = classify(paths, ["app.py"], imports_complete=attested)
                    self.assertEqual(result["classification"], "related")
                    self.assertFalse(any("outside the diff" in detail for detail in result["evidence"]))

    def test_unrelated_evidence_and_overlap(self):
        paths = ["tests/test_globe.py", "tests/fixtures/globe.json", "tests/globe_helper.py", "app.py"]
        self.assertEqual(classify(paths, ["docs/readme.md"])["classification"], "related")
        outside = classify(paths, ["docs/readme.md"], imports_complete=True)
        self.assertEqual(outside["classification"], "unrelated")
        for evidence in ({"recent_failures": ["https://github.com/o/r/actions/runs/1"]}, {"rerun": "passed"}):
            with self.subTest(evidence=evidence):
                self.assertEqual(classify(["tests/test_globe.py"], ["app.py"], **evidence)["classification"], "unrelated")
        touched = classify(paths, ["app.py"], imports_complete=True, rerun="passed")
        self.assertEqual(touched["classification"], "related")
        self.assertIn("diff touches supplied paths: app.py", touched["evidence"])
        unknown = classify([], ["app.py"], rerun="failed")
        self.assertEqual(unknown["classification"], "related")

    def test_signals_round_trip_through_holds_and_progress_notes(self):
        signal = {"repository": "repo", "check": "browser", "test_id": "globe::reads rtl",
                  "run_urls": ["https://github.com/o/r/actions/runs/9"], "head": HEAD}
        hold = f"Captain (the quarantine item): red check. {signal_text(signal)}"
        self.assertEqual(parse_signal(hold), signal)
        self.assertIsNone(parse_signal("flaky_test_signal {not json"))
        self.assertIsNone(parse_signal(signal_text({"check": "browser"})))
        self.assertIsNone(parse_signal(signal_text({"check": "browser", "test_id": "t", "run_urls": 5})))
        execution = {"wait_reason": hold, "writer": {"progress_note": "Note " + signal_text(signal)}}
        self.assertEqual(execution_signals(execution), [signal, signal])
        self.assertEqual(execution_signals({"wait_reason": None, "writer": None}), [])

    def test_flag_kind_dedupes_by_repository_and_test(self):
        self.assertEqual(flag_kind("repo", "t"), flag_kind("repo", "t"))
        self.assertNotEqual(flag_kind("repo", "t"), flag_kind("other", "t"))
        self.assertRegex(flag_kind("repo", "t"), r"^[a-z][a-z0-9_]{0,63}$")
        kind = flag_kind("repo", "t")
        self.assertEqual(quarantine_flags({"goal": f"Quarantine {kind} and fix it; also {kind}"}), [kind])


class DetectionTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "flaky-ledger.json"

    def test_run_evidence_finds_fail_then_pass_and_latest_failures(self):
        rows = [run(1, "failure", minutes=5), run(2, "success"), run(3, "failure", name="lint"),
                run(4, "success", sha=TIP, name="lint"), {**run(5, "failure", name="slow"), "status": "in_progress"}]
        found = list(run_evidence(rows, HEAD, {"ci", "lint", "slow"}, NOW))
        self.assertEqual([(name, kind) for name, kind, _, _ in found], [("ci", "fail_then_pass"), ("lint", "failed")])
        self.assertEqual(found[0][2], "https://github.com/example/repo/runs/1")
        self.assertEqual(found[0][3], NOW - timedelta(minutes=5))
        self.assertEqual(list(run_evidence([run(1, "success"), run(2, "failure")], HEAD, {"ci"}, NOW))[0][1], "failed")

    def test_suspects_need_a_strong_signal_and_fold_into_writer_test_ids(self):
        ledger = Ledger(self.path)
        test = check_test_id("ci")
        ledger.record("repo", test, "failed", PR, "u1", NOW)
        ledger.record("repo", test, "failed", PR, "u1", NOW + timedelta(hours=1))
        self.assertEqual(len(ledger.entries), 1)
        ledger.record("repo", test, "failed", PR.replace("7", "8"), "u2", NOW)
        self.assertEqual(ledger.suspects(), {}, "red checks on two PRs may be their own regressions")
        self.assertEqual(list(run_evidence([run(1, "cancelled"), run(2, "success")], HEAD, {"ci"}, NOW)), [])
        for kind in ("fail_then_pass", "writer_signal", "base_failure"):
            with self.subTest(kind=kind):
                single = Ledger(self.path)
                single.record("repo", "t", kind, PR, "u", NOW)
                self.assertEqual(list(single.suspects()), [("repo", "t")])
        ledger.record("repo", test, "fail_then_pass", PR, "u3", NOW)
        ledger.record("repo", "globe::rtl", "writer_signal", PR, "u4", NOW, check="ci")
        self.assertEqual(list(ledger.suspects()), [("repo", "globe::rtl")])
        self.assertEqual(len(ledger.suspects()[("repo", "globe::rtl")]), 4)
        linked = ledger.suspects({flag_kind("repo", test): "item-q"})
        self.assertEqual(list(linked), [("repo", test)], "an item linking the check-level flag keeps it")
        ledger.prune(NOW + timedelta(days=7, seconds=1))
        self.assertEqual(ledger.entries, [])

    def test_flags_are_raised_once_linked_and_cleared(self):
        api, ledger = FakeAPI(), Ledger(self.path)
        self.assertEqual(sync_flags(api.call, ledger, {}, NOW), [])
        kind = flag_kind("repo", "check:ci")
        ledger.record("repo", "check:ci", "fail_then_pass", PR, "https://github.com/x/runs/1", NOW)
        ledger.record("repo", "check:ci", "failed", PR.replace("7", "8"), "https://github.com/x/runs/2", NOW)
        self.assertEqual(sync_flags(api.call, ledger, {}, NOW), [kind])
        flag = api.flags[kind]
        self.assertTrue(flag["reason"].startswith("repo: test check:ci suspected flaky across 2 source(s)"))
        self.assertIn("No quarantine item yet", flag["reason"])
        self.assertIn("https://github.com/x/runs/1", flag["reason"])
        self.assertIn("phx shift prompt flaky-tests", flag["recovery"])
        sync_flags(api.call, ledger, {}, NOW)
        self.assertEqual(api.writes, [("put", kind)])
        sync_flags(api.call, ledger, {kind: "item-q"}, NOW)
        self.assertIn("Quarantine item: item-q", api.flags[kind]["reason"])
        self.assertTrue(api.flags[kind]["recovery"].startswith("Informational"))
        ledger.save()
        reloaded = Ledger.load(self.path)
        self.assertEqual((reloaded.entries, reloaded.raised), (ledger.entries, [kind]))
        api.flags[FLAG_PREFIX + "0" * 24] = {"kind": FLAG_PREFIX + "0" * 24, "reason": "other: x",
                                              "recovery": "r", "source": "stored"}
        self.assertEqual(sync_flags(api.call, reloaded, {}, NOW + timedelta(days=8)), [])
        self.assertEqual(api.writes[-1], ("clear", kind))
        self.assertIn(FLAG_PREFIX + "0" * 24, api.flags)

    def test_registry_convention(self):
        root = Path(__file__).resolve().parents[1]
        own = json.loads((root / ".github" / "quarantine.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_registry(own), [])
        entry = {"test": "t", "item": "i", "date": "2026-12-16", "reenable": "20 fresh passes", "runners": ["linux"]}
        self.assertEqual(validate_registry({"quarantined": [entry]}), [])
        problems = validate_registry({"quarantined": [entry, {**entry, "date": "16/12", "extra": 1}]})
        self.assertEqual(len(problems), 3, problems)
        self.assertTrue(validate_registry([]))


class ReconcilerFlakyTest(unittest.TestCase):
    def test_a_pass_raises_deduplicated_flags_from_runs_base_and_writer_signals(self):
        with TemporaryDirectory() as root:
            signal = {"repository": "repo", "check": "browser", "test_id": "globe::rtl",
                      "run_urls": ["https://github.com/example/repo/actions/runs/9"], "head": HEAD}
            executions = [
                {"id": "e1", "item_id": "one", "repository_id": "repo", "primary_pr_url": PR,
                 "target": "checked_in", "target_branch": "main", "publication_mode": "ready"},
                {"id": "e2", "item_id": "two", "repository_id": "repo", "primary_pr_url": PR,
                 "target": "checked_in", "publication_mode": "ready", "goal": "Quarantine",
                 "wait_reason": "Captain (item): red. " + signal_text(signal)},
                {"id": "e3", "item_id": "quarantine", "repository_id": "other", "target": "checked_in",
                 "publication_mode": "ready", "goal": f"Quarantine {flag_kind('repo', 'globe::rtl')}"},
            ]
            api = FakeAPI(executions)
            github = FakeGitHub([pull_request(HEAD, item_branch("one"))])
            github.get_branch_tip = lambda branch: TIP
            github.get_commit_checks = lambda sha, **options: CommitChecks(sha, (run(5, "failure", sha=TIP),), ())
            reconciler = Reconciler({"reconciler_id": "r", "validation_policy": "policy.json",
                                     "repositories": {"repo": {"base_branch": "main"}}},
                                    Path(root) / "state", api, github_token="t", github_client=lambda *a, **k: github)
            policy = SimpleNamespace(ready_checks=(SimpleNamespace(name="ci", kind=CheckKind.CHECK_RUN),),
                                     draft_checks=(), local_checks=())
            collected = CheckCollection(GateResult(GateState.FAILED, ("ci failed",)), head_runs=(run(1, "failure"),))
            with patch.object(Reconciler, "policy", return_value=policy), \
                    patch("phalanx.reconciler.collect_github_checks", return_value=collected):
                errors = reconciler.run_pass()["errors"]
                self.assertEqual(len(errors), 1)
                self.assertIn("repositories without reconciler mappings: other (1 active)", errors[0])
                self.assertEqual(reconciler.run_pass()["errors"], [])
            check, writer = flag_kind("repo", "check:ci"), flag_kind("repo", "globe::rtl")
            self.assertEqual(sorted(api.writes), sorted([("put", check), ("put", writer)]))
            self.assertIn("base_failure base:main", api.flags[check]["reason"])
            self.assertIn("Quarantine item: quarantine", api.flags[writer]["reason"])
            self.assertTrue((Path(root) / "state" / "flaky-ledger.json").exists())


class CheckFailureCommandTest(unittest.TestCase):
    def args(self, *options, base="origin/main", head=HEAD):
        parser = ArgumentParser()
        configure_work_parser(parser)
        return parser.parse_args([
            "check-failure", "--repository", "repo", "--base", base, "--head", head,
            "--check", "browser", "--test", "globe::rtl", "--run-url", "https://github.com/o/r/actions/runs/9",
            "--test-path", "tests/globe.spec.ts", "--runner", "ubuntu-latest", *options,
        ])

    def check(self, api, args, changed):
        with patch("phalanx.work_cli.git_text", side_effect=[str(Path.cwd()) + "\n", changed + "\0"]):
            return check_failure(api, args)

    def binding(self, status="waiting_for_external"):
        return {"version": 4, "id": "e", "item_id": "i", "writer": {"attempt_id": None},
                "state": {"stage": "delivery", "status": status}}

    def fake(self, status="waiting_for_external"):
        calls = []

        def api(route, body=None, key=None, **options):
            calls.append((route, body))
            return self.binding(status) if route == "/v1/writer" else {"ok": True}
        return api, calls

    def test_unrelated_failure_records_progress_signal_and_hold(self):
        api, calls = self.fake()
        result = self.check(api, self.args("--test-path", "app.ts", "--imports-complete"), "docs/note.md")
        self.assertEqual(result["classification"], "unrelated")
        progress = next(body for route, body in calls if route == "/v1/writer/progress")
        self.assertIn("supplied paths: 2 (complete import set: attested)", progress["note"])
        self.assertIn("imports are outside the diff", progress["note"])
        self.assertEqual(parse_signal(progress["note"])["runner"], "ubuntu-latest")
        hold = next(body for route, body in calls if route.endswith("/result"))
        self.assertEqual((hold["outcome"], hold["expected_version"]), ("external_wait", 4))
        self.assertEqual(parse_signal(hold["wait"]["reason"])["flag"], flag_kind("repo", "globe::rtl"))
        self.assertIn("is quarantined on the base, or browser passes on " + HEAD, hold["wait"]["trigger"])

    def test_related_or_green_failures_do_not_hold(self):
        for options, changed, classification in (
            ((), "app.ts", "related"),
            ((), "tests/globe.spec.ts", "related"),
            (("--rerun", "passed"), "app.ts", "unrelated"),
        ):
            with self.subTest(options=options, changed=changed):
                api, calls = self.fake()
                result = self.check(api, self.args(*options), changed)
                self.assertEqual((result["classification"], result["hold"]), (classification, None))
                note = next(body["note"] for route, body in calls if route == "/v1/writer/progress")
                self.assertIn("supplied paths: 1 (complete import set: not attested)", note)
                self.assertNotIn("imports are outside the diff", note)
                self.assertEqual(parse_signal(note) is not None, classification == "unrelated")
                self.assertFalse(any(route.endswith("/result") for route, _ in calls))
        api, calls = self.fake(status="running")
        args = self.args("--recent-failure", "https://github.com/o/r/actions/runs/8")
        self.assertTrue(self.check(api, args, "app.ts")["hold"].startswith("not recorded"))
        with self.assertRaisesRegex(ValueError, "full PR head"):
            check_failure(api, self.args(head="abc"))

    def test_real_diff_checks_path_aliases_and_renamed_imports(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            test = root / "tests" / "globe.spec.ts"
            imported = "caf\u00e9.ts"
            test.parent.mkdir()
            test.touch()
            (root / imported).write_text("export const x = 1;\n", encoding="utf-8")
            git(root, "init", "-q")
            git(root, "add", ".")
            git(root, "commit", "-qm", "base")
            base = git(root, "rev-parse", "HEAD")
            git(root, "mv", imported, "renamed.ts")
            git(root, "commit", "-qm", "rename import")
            head = git(root, "rev-parse", "HEAD")
            cases = [(root / imported, 2), (test, 1), ("tests/../tests/globe.spec.ts", 1)]
            if os.name == "nt":
                for path, count in ((root / imported, 2), (test, 1)):
                    absolute = str(path).removeprefix("\\\\?\\")
                    extended = "\\\\?\\UNC\\" + absolute[2:] if absolute.startswith("\\\\") else "\\\\?\\" + absolute
                    cases.append((extended, count))
            for path, count in cases:
                with self.subTest(path=path):
                    api, calls = self.fake()
                    args = self.args("--imports-complete", "--test-path", str(path), base=base, head=head)
                    result = check_failure(api, args, cwd=test.parent)
                    self.assertEqual((result["classification"], result["hold"]), ("related", None))
                    note = next(body["note"] for route, body in calls if route == "/v1/writer/progress")
                    self.assertIn(f"supplied paths: {count} (complete import set: attested)", note)
                    if count == 2:
                        self.assertIn(f"diff touches supplied paths: {imported}", note)
                    self.assertIsNone(parse_signal(note))


if __name__ == "__main__":
    unittest.main()
