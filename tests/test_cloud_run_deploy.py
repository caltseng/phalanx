import hashlib
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

root = Path(__file__).resolve().parents[1]
with mock.patch.object(sys, "path", [str(root), *sys.path]):
    from scripts import cloud_run_deploy, server_package, server_source

deploy = vars(cloud_run_deploy)
Refusal = deploy["Refusal"]


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def revision(image, **overrides):
    spec = {"serviceAccountName": "runtime@example", "containers": [
        {"image": image, "env": [{"name": "PHALANX_STORAGE", "value": "postgres"}],
         "resources": {"limits": {"cpu": "1", "memory": "512Mi"}}}]}
    metadata = {"name": "phalanx-00001-abc", "labels": {"serving.knative.dev/revision": "x"},
                "annotations": {"autoscaling.knative.dev/maxScale": "1",
                                "run.googleapis.com/operation-id": "one"}}
    result = {"metadata": metadata, "spec": spec, "status": {"imageDigest": image}}
    for key, value in overrides.items():
        section, name = key.split("__")
        result[section][name] = value
    return result


class TrafficAndConfigTest(unittest.TestCase):
    def test_serving_revision_requires_one_revision_with_all_traffic(self):
        self.assertEqual(deploy["serving_revision"]({"status": {"traffic": [
            {"revisionName": "old", "percent": 100, "latestRevision": True},
            {"revisionName": "new", "tag": "deploy-candidate"}]}}), "old")
        for traffic in ([], [{"revisionName": "a", "percent": 50}, {"revisionName": "b", "percent": 50}]):
            with self.subTest(traffic=traffic), self.assertRaises(Refusal):
                deploy["serving_revision"]({"status": {"traffic": traffic}})

    def test_tag_url_must_address_the_new_revision(self):
        service = {"status": {"traffic": [{"revisionName": "new", "tag": "t", "url": "https://t---x"}]}}
        self.assertEqual(deploy["tag_url"](service, "t", "new"), "https://t---x")
        with self.assertRaises(Refusal):
            deploy["tag_url"](service, "t", "other")

    def test_config_drift_ignores_image_and_volatile_metadata_only(self):
        before = revision("registry/old@sha256:1")
        after = revision("registry/new@sha256:2")
        after["metadata"]["annotations"]["run.googleapis.com/operation-id"] = "two"
        after["metadata"]["labels"]["serving.knative.dev/revision"] = "y"
        after["metadata"]["labels"]["client.knative.dev/nonce"] = "abc"
        self.assertEqual(deploy["config_drift"](before, after), [])
        changed = revision("registry/new@sha256:2", spec__serviceAccountName="other@example")
        changed["metadata"]["annotations"]["autoscaling.knative.dev/maxScale"] = "3"
        changed["metadata"]["labels"]["team"] = "x"
        self.assertEqual(deploy["config_drift"](before, changed),
                         ["annotations:autoscaling.knative.dev/maxScale", "labels:team",
                          "spec:serviceAccountName"])

    def test_config_command_requires_the_pushed_digest_without_printing_values(self):
        with tempfile.TemporaryDirectory() as directory:
            before, after = Path(directory, "before.json"), Path(directory, "after.json")
            before.write_text(json.dumps(revision("registry/old@sha256:1")), encoding="utf-8")
            changed = revision("registry/new@sha256:2")
            changed["spec"]["containers"][0]["env"][0]["value"] = "private-value"
            after.write_text(json.dumps(changed), encoding="utf-8")
            for image, expected in (("registry/new@sha256:3", "pushed image digest"),
                                    ("registry/new@sha256:2", "spec:containers")):
                stderr = io.StringIO()
                with self.subTest(image=image), redirect_stderr(stderr):
                    code = deploy["main"](["config", "--before", str(before), "--after", str(after),
                                           "--image", image])
                self.assertEqual(code, 1)
                self.assertIn(expected, stderr.getvalue())
                self.assertNotIn("private-value", stderr.getvalue())

    def test_digest_pins_the_platform_manifest_cloud_run_records(self):
        manifest = json.dumps({"schemaVersion": 2,
                               "mediaType": "application/vnd.oci.image.manifest.v1+json"}).encode()
        child = "sha256:" + "d5" * 32
        index = json.dumps({"mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
            {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": child,
             "platform": {"os": "linux", "architecture": "amd64"}},
            {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": "sha256:" + "ab" * 32,
             "platform": {"os": "unknown", "architecture": "unknown"},
             "annotations": {"vnd.docker.reference.type": "attestation-manifest"}}]}).encode()
        pushed = "registry/image@sha256:" + hashlib.sha256(manifest).hexdigest()
        self.assertEqual(deploy["image_digest"](manifest, "registry/image"), pushed)
        # Cloud Run records the amd64 child, not the attestation index (deploy run 47142189366).
        self.assertEqual(deploy["image_digest"](index, "registry/image"), f"registry/image@{child}")
        self.assertNotEqual(deploy["image_digest"](index, "registry/image"),
                            "registry/image@sha256:" + hashlib.sha256(index).hexdigest())
        ambiguous = json.loads(index)
        ambiguous["manifests"][1]["platform"] = {"os": "linux", "architecture": "amd64"}
        for raw in (json.dumps(ambiguous).encode(), b'{"mediaType": "text/plain"}'):
            with self.subTest(raw=raw), self.assertRaises(Refusal):
                deploy["image_digest"](raw, "registry/image")
        with tempfile.TemporaryDirectory() as directory:
            raw, before, after = (Path(directory, name) for name in ("m.json", "b.json", "a.json"))
            raw.write_bytes(index)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(deploy["main"](["digest", "--manifest", str(raw),
                                                 "--image", "registry/image"]), 0)
            digest = stdout.getvalue().strip().split("=", 1)[1]
            before.write_text(json.dumps(revision("registry/image@sha256:1")), encoding="utf-8")
            after.write_text(json.dumps(revision(digest)), encoding="utf-8")
            self.assertEqual(deploy["main"](["config", "--before", str(before), "--after", str(after),
                                             "--image", digest]), 0)
            raw.write_bytes(b"not json")
            with redirect_stderr(io.StringIO()):
                self.assertEqual(deploy["main"](["digest", "--manifest", str(raw),
                                                 "--image", "registry/image"]), 1)


class GoogleDeclarationTest(unittest.TestCase):
    service = {"status": {"url": "https://phalanx-abc.a.run.app"}}
    variables = {"PHALANX_DEPLOY_GOOGLE_CLIENT_ID": "client.apps.googleusercontent.com",
                 "PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS": "owner@example.com, second@example.com"}

    def test_unset_variables_declare_nothing_and_keep_todays_comparison(self):
        declaration = deploy["google_declaration"]({"UNRELATED": "x"}, self.service)
        self.assertEqual(declaration, {"env": {}, "secrets": {}})
        self.assertEqual(deploy["declaration_flags"](declaration), [])
        before = revision("registry/old@sha256:1")
        reordered = revision("registry/new@sha256:2")
        reordered["spec"]["containers"][0]["env"].insert(0, {"name": "A", "value": "1"})
        self.assertEqual(deploy["config_drift"](before, revision("registry/new@sha256:2"), declaration), [])
        self.assertEqual(deploy["config_drift"](before, reordered, declaration), ["spec:containers"])

    def test_declares_values_and_secret_manager_references_only(self):
        declaration = deploy["google_declaration"](self.variables, self.service)
        self.assertEqual(declaration["env"], {
            "PHALANX_GOOGLE_CLIENT_ID": "client.apps.googleusercontent.com",
            "PHALANX_GOOGLE_REDIRECT_URL": "https://phalanx-abc.a.run.app/operator/auth/google/callback",
            "PHALANX_GOOGLE_ALLOWED_EMAILS": "owner@example.com,second@example.com"})
        self.assertEqual(declaration["secrets"], {
            "PHALANX_GOOGLE_CLIENT_SECRET": {"name": "phalanx-google-client-secret", "version": "latest"},
            "PHALANX_SESSION_SECRET": {"name": "phalanx-session-secret", "version": "latest"}})
        self.assertEqual(deploy["declaration_flags"](declaration), [
            "--update-env-vars=^|^PHALANX_GOOGLE_CLIENT_ID=client.apps.googleusercontent.com"
            "|PHALANX_GOOGLE_REDIRECT_URL=https://phalanx-abc.a.run.app/operator/auth/google/callback"
            "|PHALANX_GOOGLE_ALLOWED_EMAILS=owner@example.com,second@example.com",
            "--update-secrets=PHALANX_GOOGLE_CLIENT_SECRET=phalanx-google-client-secret:latest,"
            "PHALANX_SESSION_SECRET=phalanx-session-secret:latest"])
        custom = dict(self.variables, PHALANX_DEPLOY_GOOGLE_REDIRECT_URL="https://scribe.example/operator/auth/google/callback",
                      PHALANX_DEPLOY_SESSION_SECRET_NAME="other-session")
        declaration = deploy["google_declaration"](custom, {})
        self.assertEqual(declaration["env"]["PHALANX_GOOGLE_REDIRECT_URL"],
                         "https://scribe.example/operator/auth/google/callback")
        self.assertEqual(declaration["secrets"]["PHALANX_SESSION_SECRET"]["name"], "other-session")

    def test_refuses_partial_or_invalid_declarations_without_printing_values(self):
        cases = [{"PHALANX_DEPLOY_SESSION_SECRET_NAME": "custom-session-name"},
                 {"PHALANX_DEPLOY_GOOGLE_CLIENT_ID": "client-only"},
                 dict(self.variables, PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS="not-an-email"),
                 dict(self.variables, PHALANX_DEPLOY_GOOGLE_REDIRECT_URL="http://scribe.example/operator/auth/google/callback"),
                 dict(self.variables, PHALANX_DEPLOY_GOOGLE_CLIENT_SECRET_NAME="secret value/with:chars")]
        for environ in cases:
            with self.subTest(environ=environ), self.assertRaises(Refusal) as raised:
                deploy["google_declaration"](environ, self.service)
            for value in environ.values():
                self.assertNotIn(value, str(raised.exception))
        with self.assertRaisesRegex(Refusal, "REDIRECT_URL"):
            deploy["google_declaration"](self.variables, {})

    def test_config_accepts_exactly_the_declared_settings(self):
        declaration = deploy["google_declaration"](self.variables, self.service)
        before = revision("registry/old@sha256:1")
        before["spec"]["containers"][0]["env"].append({"name": "PHALANX_GOOGLE_CLIENT_ID", "value": "stale"})
        after = revision("registry/new@sha256:2")
        # gcloud records env in its own order; secrets become Secret Manager references.
        after["spec"]["containers"][0]["env"] = [
            {"name": "PHALANX_GOOGLE_ALLOWED_EMAILS", "value": "owner@example.com,second@example.com"},
            {"name": "PHALANX_GOOGLE_CLIENT_ID", "value": "client.apps.googleusercontent.com"},
            {"name": "PHALANX_GOOGLE_CLIENT_SECRET", "valueFrom": {"secretKeyRef": {
                "key": "latest", "name": "phalanx-google-client-secret"}}},
            {"name": "PHALANX_GOOGLE_REDIRECT_URL",
             "value": "https://phalanx-abc.a.run.app/operator/auth/google/callback"},
            {"name": "PHALANX_SESSION_SECRET", "valueFrom": {"secretKeyRef": {
                "key": "latest", "name": "phalanx-session-secret"}}},
            {"name": "PHALANX_STORAGE", "value": "postgres"}]
        self.assertEqual(deploy["config_drift"](before, after, declaration), [])
        # Without the declaration the same revision is drift.
        self.assertEqual(deploy["config_drift"](before, after), ["spec:containers"])
        drifted = []
        for change in ("extra", "secret-version", "missing", "account"):
            changed = json.loads(json.dumps(after))
            env = changed["spec"]["containers"][0]["env"]
            if change == "extra":
                env.append({"name": "OTHER", "value": "x"})
            elif change == "secret-version":
                env[2]["valueFrom"]["secretKeyRef"]["key"] = "3"
            elif change == "missing":
                del env[4]
            else:
                changed["spec"]["serviceAccountName"] = "other@example"
            drifted.append(deploy["config_drift"](before, changed, declaration))
        self.assertEqual(drifted, [["spec:containers"]] * 3 + [["spec:serviceAccountName"]])

    def test_declare_and_config_commands_round_trip_through_files(self):
        with tempfile.TemporaryDirectory() as directory:
            service, declared, flags, before, after = (
                Path(directory, name) for name in ("s.json", "d.json", "f", "b.json", "a.json"))
            service.write_text(json.dumps(self.service), encoding="utf-8")
            for environ, expected in (({}, "google=unmanaged"), (self.variables, "google=declared")):
                stdout = io.StringIO()
                with self.subTest(expected=expected), redirect_stdout(stdout), \
                        mock.patch.dict(os.environ, environ, clear=False):
                    for name in deploy["GOOGLE_VARIABLES"]:
                        if name not in environ:
                            os.environ.pop(name, None)
                    self.assertEqual(deploy["main"](["declare", "--service", str(service), "--output",
                                                     str(declared), "--flags", str(flags)]), 0)
                self.assertEqual(stdout.getvalue().strip(), expected)
            arguments = flags.read_bytes().split(b"\0")
            self.assertEqual(arguments[-1], b"")
            self.assertEqual([argument.split(b"=", 1)[0] for argument in arguments[:-1]],
                             [b"--update-env-vars", b"--update-secrets"])
            before.write_text(json.dumps(revision("registry/old@sha256:1")), encoding="utf-8")
            applied = deploy["declared_revision"](revision("registry/new@sha256:2"),
                                                  json.loads(declared.read_text(encoding="utf-8")))
            after.write_text(json.dumps(applied), encoding="utf-8")
            command = ["config", "--before", str(before), "--after", str(after),
                       "--image", "registry/new@sha256:2"]
            self.assertEqual(deploy["main"](command + ["--declared", str(declared)]), 0)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(deploy["main"](command), 1)


class MaintenanceRolloutTest(unittest.TestCase):
    def setUp(self):
        self.image = "registry/image@sha256:" + "a" * 64
        self.before = revision(self.image)
        self.previous = self.before["metadata"]["name"]
        self.before["metadata"]["annotations"].update(
            {deploy["CPU_IDLE"]: "false", deploy["REVISION_MIN"]: "1"})
        self.service = {"status": {"url": "https://phalanx-abc.a.run.app", "traffic": [
            {"revisionName": self.previous, "percent": 100}]},
            "metadata": {"annotations": {deploy["SERVICE_MIN"]: "1", "run.googleapis.com/maxScale": "3"}}}
        self.senders = {"queue": "projects/test-project/locations/us-central1/queues/maintenance",
                        "task_identity": "task-sender@test-project.iam.gserviceaccount.com=101",
                        "scheduler_identity": "scheduler-sender@test-project.iam.gserviceaccount.com=202"}

    def declare(self, phase, before=None, **overrides):
        request = dict(self.senders, phase=phase)
        if phase != "receiver-only":
            request["epoch_floor"] = 51
        request.update(overrides)
        return deploy["maintenance_rollout"](request, self.service, before or self.before, "test-project")

    def test_receiver_first_then_warm_external_then_request_billing(self):
        receiver = self.declare("receiver-only")
        warm_revision = deploy["declared_revision"](self.before, receiver)
        self.assertNotIn(deploy["EPOCH"], receiver["env"])
        self.assertEqual(deploy["config_drift"](self.before, warm_revision, receiver), [])
        self.assertEqual(len(deploy["declaration_flags"](receiver)), 1)
        for phase in ("external-warm", "external-request"):
            with self.assertRaisesRegex(Refusal, "Rollout requires"):
                self.declare(phase)
        with mock.patch.object(cloud_run_deploy.time, "time_ns", return_value=0):
            warm = self.declare("external-warm", warm_revision)
            external = deploy["declared_revision"](warm_revision, warm)
            self.assertEqual(warm["env"][deploy["EPOCH"]], "52")
            self.assertNotIn("service_min", warm)
            with self.assertRaisesRegex(Refusal, "unchanged"):
                self.declare("external-request", external, queue=self.senders["queue"] + "-other")
            cutover = self.declare("external-request", external)
        self.assertEqual(cutover["env"][deploy["EPOCH"]], "53")
        self.assertEqual(cutover["service_min"], "0")
        self.assertEqual(deploy["declaration_flags"](cutover)[-2:],
                         ["--cpu-throttling", "--min-instances=default"])
        candidate = deploy["declared_revision"](external, cutover)
        self.assertEqual(deploy["config_drift"](external, candidate, cutover), [])
        annotations = candidate["metadata"]["annotations"]
        del annotations[deploy["CPU_IDLE"]]
        annotations[deploy["REVISION_MIN"]] = "0"
        self.assertEqual(deploy["config_drift"](external, candidate, cutover), [])
        annotations[deploy["CPU_IDLE"]] = "false"
        self.assertEqual(deploy["config_drift"](external, candidate, cutover),
                         ["annotations:" + deploy["CPU_IDLE"]])
        annotations[deploy["CPU_IDLE"]] = "true"
        candidate["metadata"]["annotations"][deploy["REVISION_MIN"]] = "1"
        self.assertEqual(deploy["config_drift"](external, candidate, cutover),
                         ["annotations:" + deploy["REVISION_MIN"]])
        with self.assertRaisesRegex(Refusal, deploy["SERVICE_MIN"]):
            deploy["verify_service"](self.service, self.service, cutover)
        after = json.loads(json.dumps(self.service))
        del after["metadata"]["annotations"][deploy["SERVICE_MIN"]]
        deploy["verify_service"](self.service, after, cutover)
        after["metadata"]["annotations"]["run.googleapis.com/maxScale"] = "20"
        with self.assertRaisesRegex(Refusal, "maxScale"):
            deploy["verify_service"](self.service, after, cutover)

    def test_ordinary_deploy_preserves_unmanaged_sidecars(self):
        self.before["spec"]["containers"].append({"name": "sidecar", "image": "registry/sidecar"})
        template = json.loads(json.dumps(self.before))
        self.service["spec"] = {"template": template}
        self.assertEqual(deploy["ordinary_epoch"](self.service, self.before, None), {})
        template["spec"]["containers"][1]["env"] = [{"name": deploy["EPOCH"], "value": "42"}]
        with self.assertRaisesRegex(Refusal, "exactly one container"):
            deploy["ordinary_epoch"](self.service, self.before, None)

    def test_regular_deploy_advances_epoch_without_switching_modes(self):
        receiver = deploy["declared_revision"](self.before, self.declare("receiver-only"))
        with mock.patch.object(cloud_run_deploy.time, "time_ns", return_value=0):
            external = deploy["declared_revision"](receiver, self.declare("external-warm", receiver))
            newer = deploy["declared_revision"](external, {"env": {deploy["EPOCH"]: "60"}})
            self.service["spec"] = {"template": newer}
            with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, clear=True):
                service, before, declared, flags = (Path(directory, name) for name in ("s", "b", "d", "f"))
                service.write_text(json.dumps(self.service), encoding="utf-8")
                command = ["declare", "--service", str(service), "--before", str(before),
                           "--output", str(declared), "--flags", str(flags)]
                before.write_text(json.dumps(external), encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(deploy["main"](command), 0)
                self.assertEqual(json.loads(declared.read_text(encoding="utf-8"))["env"],
                                 {deploy["EPOCH"]: "61"})
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(deploy["main"](command + ["--epoch-floor", "90"]), 0)
                self.assertEqual(json.loads(declared.read_text(encoding="utf-8"))["env"],
                                 {deploy["EPOCH"]: "91"})
                before.write_text(json.dumps(receiver), encoding="utf-8")
                with redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(deploy["main"](command), 1)
                self.assertIn("Serving and template maintenance settings differ", stderr.getvalue())

    def test_rejects_unrelated_or_partial_declarations(self):
        for overrides in ({"concurrency": 80}, {"queue": ""},
                          {"scheduler_identity": self.senders["task_identity"]},
                          {"task_identity": "task-sender@wrong-project.iam.gserviceaccount.com=101"}):
            with self.subTest(overrides=overrides), self.assertRaises(Refusal):
                self.declare("receiver-only", **overrides)

    def test_rollback_restores_both_service_scaling_and_warm_revision(self):
        rollback = deploy["rollback_plan"](self.service, self.before)
        self.assertEqual(rollback, {"image": self.image, "revision": self.previous,
                                   "service_flags": ["--min=1"],
                                   "traffic_flags": ["--to-revisions=" + self.previous + "=100"]})
        after = json.loads(json.dumps(self.service))
        after["metadata"]["annotations"][deploy["SERVICE_MIN"]] = "0"
        after["status"]["traffic"][0]["revisionName"] = "candidate"
        # Restoring only traffic leaves the service minimum changed.
        after["status"]["traffic"][0]["revisionName"] = rollback["revision"]
        with self.assertRaisesRegex(Refusal, deploy["SERVICE_MIN"]):
            deploy["verify_service"](self.service, after, {})
        after["metadata"]["annotations"][deploy["SERVICE_MIN"]] = "1"
        deploy["verify_service"](self.service, after, {})
        self.assertEqual(deploy["serving_revision"](after), self.previous)
        self.assertEqual(deploy["config_drift"](self.before, self.before), [])
        del self.service["metadata"]["annotations"][deploy["SERVICE_MIN"]]
        self.assertEqual(deploy["rollback_plan"](self.service, self.before)["service_flags"], ["--min=0"])


class PlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.repo = Path(cls.directory.name)
        git(cls.repo, "init", "-q")
        git(cls.repo, "config", "user.email", "test@example.com")
        git(cls.repo, "config", "user.name", "Test")
        git(cls.repo, "config", "commit.gpgsign", "false")
        for source in [root / "server/internal/postgres/migration-ledger.json",
                       root / "server/internal/sqlite/schema.sql",
                       *sorted((root / "server/internal/postgres/migrations").glob("*.sql"))]:
            target = cls.repo / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
        cls.commits = {"base": cls.commit("base")}
        (cls.repo / "server/internal/postgres/admin.go").write_text(
            "package postgres\n\nconst SchemaVersion = unrelated\n", encoding="utf-8")
        cls.commits["code"] = cls.commit("code")
        for path in ("docs/deployment.md", "phalanx/prompts/worker.md"):
            target = cls.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("Local operator guidance.\n", encoding="utf-8")
        cls.commits["docs"] = cls.commit("policy docs")
        sqlite = cls.repo / "server/internal/sqlite/schema.sql"
        sqlite.write_text(re.sub(r"(?<=user_version=)\d+", "987", sqlite.read_text(encoding="utf-8")),
                          encoding="utf-8")
        cls.commits["sqlite"] = cls.commit("sqlite")
        (cls.repo / "server/internal/postgres/migrations/006_new.sql").write_text("SELECT 1;\n")
        cls.commits["schema"] = cls.commit("schema")

    @classmethod
    def commit(cls, message):
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(cls.repo, "rev-parse", "HEAD")

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def plan(self, deployed, candidate):
        return deploy["plan"](str(self.repo), deployed, candidate)

    def test_deploys_code_changes_and_skips_current_or_superseded_commits(self):
        self.assertEqual(self.plan(self.commits["base"], self.commits["code"])[0], "deploy")
        self.assertEqual(self.plan(self.commits["code"], self.commits["code"])[0], "skip")
        self.assertEqual(self.plan(self.commits["code"], self.commits["base"])[0], "skip")

    def test_refuses_schema_changes_and_unprovable_serving_images(self):
        with self.assertRaisesRegex(Refusal, "different PostgreSQL or logical SQLite schema"):
            self.plan(self.commits["code"], self.commits["sqlite"])
        with self.assertRaisesRegex(Refusal, "complete PostgreSQL migration ledger"):
            self.plan(self.commits["code"], self.commits["schema"])
        for deployed in ("unversioned", "f" * 40, ""):
            with self.subTest(deployed=deployed), self.assertRaisesRegex(Refusal, "known commit"):
                self.plan(deployed, self.commits["code"])

    def test_plan_command_reads_the_serving_build_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            build = Path(directory, "build.json")
            build.write_text(json.dumps({"revision": self.commits["base"]}), encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = deploy["main"](["plan", "--repo", str(self.repo), "--deployed-build", str(build),
                                       "--candidate", self.commits["code"]])
            self.assertEqual(code, 0)
            self.assertIn("action=deploy\n", stdout.getvalue())
            build.write_text("", encoding="utf-8")
            with redirect_stderr(io.StringIO()):
                self.assertEqual(deploy["main"](["plan", "--repo", str(self.repo), "--deployed-build",
                                                 str(build), "--candidate", self.commits["code"]]), 1)


    def test_docs_push_does_not_retry_an_unpromoted_runtime_commit(self):
        serving, unpromoted, docs = (self.commits[k] for k in ("base", "code", "docs"))
        self.assertEqual(self.plan(serving, docs)[0], "deploy")
        with tempfile.TemporaryDirectory() as directory:
            push_range = Path(directory, "range")
            for before, expected in ((unpromoted, "false"), (serving, "true")):
                push_range.write_text(f"{before}\n{docs}\n", encoding="utf-8")
                with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                    code = deploy["main"](["push", "--repo", str(self.repo), "--range", str(push_range),
                                           "--candidate", docs])
                self.assertEqual(code, 0)
                self.assertEqual(stdout.getvalue(), f"eligible={expected}\n")
                self.assertEqual("::notice::" in stderr.getvalue(), expected == "false")

    def test_bad_or_missing_push_evidence_never_enables_deploy(self):
        before, after = self.commits["base"], self.commits["code"]
        with tempfile.TemporaryDirectory() as directory:
            push_range = Path(directory, "range")
            for range_text, candidate in ((None, after), (f"{before}\n{after}\nextra\n", after),
                                          (f"{before}\n{after}\n", before),
                                          (f"{'0' * 40}\n{after}\n", after),
                                          (f"{'f' * 40}\n{after}\n", after),
                                          (f"{after}\n{before}\n", before)):
                if range_text:
                    push_range.write_text(range_text, encoding="utf-8")
                with self.subTest(range=range_text), redirect_stdout(io.StringIO()) as stdout, \
                        redirect_stderr(io.StringIO()) as stderr:
                    code = deploy["main"](["push", "--repo", str(self.repo), "--range", str(push_range),
                                           "--candidate", candidate])
                    self.assertEqual(code, 1)
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertIn("::error::", stderr.getvalue())

    def test_embedded_docs_workflow_and_build_inputs_are_eligible(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            git(repo, "init", "-q")
            git(repo, "config", "user.email", "test@example.com")
            git(repo, "config", "user.name", "Test")
            git(repo, "config", "commit.gpgsign", "false")
            git(repo, "commit", "-qm", "baseline", "--allow-empty")
            push_range = repo / ".git" / "range"
            for path in ("server/internal/httpapi/contract-docs/worker.md", "server/internal/postgres/migrations/x.sql",
                         "server/assets/guide.md", "server/go.sum", "server/Dockerfile.dockerignore",
                         "server/.gitattributes",
                         ".github/workflows/deploy.yml", ".github/actions/setup-ci/action.yml",
                         "scripts/server_source.py"):
                with self.subTest(path=path):
                    before = git(repo, "rev-parse", "HEAD")
                    target = repo / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("new input\n", encoding="utf-8")
                    git(repo, "add", "--", path)
                    git(repo, "commit", "-qm", "new input")
                    after = git(repo, "rev-parse", "HEAD")
                    push_range.write_text(f"{before}\n{after}\n", encoding="utf-8")
                    self.assertTrue(deploy["push_eligible"](str(repo), push_range, after))
            git(repo, "mv", "--", "scripts/server_source.py", "former-source.md")
            git(repo, "commit", "-qm", "move input out of build")
            candidate = git(repo, "rev-parse", "HEAD")
            push_range.write_text(f"{after}\n{candidate}\n", encoding="utf-8")
            self.assertTrue(deploy["push_eligible"](str(repo), push_range, candidate))


class AdditivePlanTest(unittest.TestCase):
    """The pipeline may ship declared additive migrations past a tolerant serving build."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.repo = Path(cls.directory.name)
        git(cls.repo, "init", "-q")
        git(cls.repo, "config", "user.email", "test@example.com")
        git(cls.repo, "config", "user.name", "Test")
        git(cls.repo, "config", "commit.gpgsign", "false")
        for source in [root / "server/internal/sqlite/schema.sql",
                       *sorted((root / "server/internal/postgres/migrations").glob("*.sql"))]:
            target = cls.repo / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
        admin = cls.repo / "server/internal/postgres/admin.go"
        admin.write_text("// Old Go source is not parsed.\n", encoding="utf-8")
        cls.commits = {}
        migrations = cls.repo / "server/internal/postgres/migrations"
        later = {path: path.read_bytes() for path in migrations.glob("*.sql") if path.name[:3] > "009"}
        for path in later:
            path.unlink()
        cls.commits["pre-manifest"] = cls.commit("pre-manifest")
        for path, body in later.items():
            path.write_bytes(body)
        cls.legacy_blob = git(cls.repo, "rev-parse", "HEAD:server/internal/postgres/admin.go")
        manifest_path = "server/internal/postgres/migration-ledger.json"
        manifest = cls.repo / manifest_path
        original = json.loads((root / manifest_path).read_text(encoding="utf-8"))
        manifest.write_text(json.dumps(original), encoding="utf-8")
        sqlite = cls.repo / "server/internal/sqlite/schema.sql"
        sql = "PRAGMA user_version=30;\nCREATE TABLE example(id INTEGER);\n"
        sqlite.write_text(sql, encoding="utf-8")
        for filename in ("admin.go", "store.go"):
            sqlite.with_name(filename).write_text("// reviewed SQLite runtime\n", encoding="utf-8")
        cls.commits["tolerant"] = cls.commit("tolerant")
        latest = max(migrations.glob("*.sql"))
        number = int(latest.name.split("_", 1)[0]) + 1
        name = f"{number:03d}_future.sql"
        (cls.repo / "server/internal/postgres/migrations" / name).write_text("CREATE TABLE future(id int);\n")
        additive = original + [[name, True]]
        for kind, entries in (("false", original + [[name, False]]),
                              ("true", additive), ("unordered", additive[::-1]),
                              ("ambiguous", original + [{"name": name, "additive": True, "Additive": False}])):
            manifest.write_text(json.dumps(entries), encoding="utf-8")
            cls.commits[kind] = cls.commit(kind)
        migration = migrations / name
        gap = f"{number + 1:03d}_future.sql"
        migration.rename(migrations / gap)
        manifest.write_text(json.dumps(original + [[gap, True]]), encoding="utf-8")
        cls.commits["gap"] = cls.commit("gapped PostgreSQL ledger")
        (migrations / gap).rename(migration)
        manifest.write_text(json.dumps(additive), encoding="utf-8")
        upgrade = sqlite.parent / "upgrades" / "031.sql"
        upgrade.parent.mkdir()
        create = "CREATE INDEX example_id ON example(id);\n"
        sqlite.write_text(sql.replace("=30", "=31") + create, encoding="utf-8")
        upgrade.write_text(create + "PRAGMA user_version=31;\n", encoding="utf-8")
        cls.commits["paired"] = cls.commit("reviewed paired extension")
        upgrade.write_text("DROP TABLE example;\nPRAGMA user_version=31;\n", encoding="utf-8")
        cls.commits["sqlite"] = cls.commit("additive PostgreSQL with nonadditive SQLite upgrade")
        upgrade.unlink()
        sqlite.write_text(sql.replace("=30", "=29"), encoding="utf-8")
        cls.commits["downgrade"] = cls.commit("additive PostgreSQL with SQLite downgrade")
        manifest.write_text(json.dumps(original), encoding="utf-8")
        migration.unlink()
        cls.commits["sqlite-only"] = cls.commit("SQLite-only downgrade")
        sqlite.write_text(sql + "DROP TABLE example;\n", encoding="utf-8")
        cls.commits["sqlite-drift"] = cls.commit("SQLite schema changed without a version bump")
        migration.write_text("CREATE TABLE future(id int);\n")
        manifest.write_text(json.dumps(additive), encoding="utf-8")
        sqlite.write_text(sql, encoding="utf-8")
        first = sorted((cls.repo / "server/internal/postgres/migrations").glob("*.sql"))[0]
        first.write_text(first.read_text(encoding="utf-8") + "-- rewritten\n", encoding="utf-8")
        cls.commits["rewritten"] = cls.commit("rewritten")

    @classmethod
    def commit(cls, message):
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(cls.repo, "rev-parse", "HEAD")

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def plan(self, deployed, candidate):
        releases = {30: self.commits["tolerant"], 31: self.commits["paired"]}
        with mock.patch.object(server_source, "_SQLITE_ADDITIVE_RELEASES", releases):
            return deploy["plan"](str(self.repo), self.commits[deployed], self.commits[candidate])

    def test_deploys_declared_additive_migrations_past_a_tolerant_serving_build(self):
        action, reason = self.plan("tolerant", "true")
        self.assertEqual(action, "deploy")
        self.assertIn("_future.sql must already be applied", reason)

    def test_deploys_reviewed_paired_sqlite_and_postgres_extension(self):
        action, reason = self.plan("tolerant", "paired")
        self.assertEqual(action, "deploy")
        self.assertIn("_future.sql must already be applied", reason)

    def test_refuses_nonadditive_changes_including_combined_sqlite_changes(self):
        for candidate in ("false", "rewritten", "sqlite", "downgrade", "sqlite-only", "sqlite-drift"):
            with self.subTest(candidate=candidate), \
                    self.assertRaisesRegex(Refusal, "different PostgreSQL or logical SQLite schema"):
                self.plan("tolerant", candidate)

    def test_refuses_unrecognized_ledgers(self):
        for candidate in ("unordered", "ambiguous", "gap"):
            with self.subTest(candidate=candidate), \
                    self.assertRaisesRegex(Refusal, "complete PostgreSQL migration ledger"):
                self.plan("tolerant", candidate)

    def test_only_exact_known_pre_manifest_builds_can_use_the_bridge(self):
        with self.assertRaisesRegex(Refusal, "operator upgrade procedure"):
            self.plan("pre-manifest", "true")
        with mock.patch.object(server_source, "_PRE_MANIFEST_ADMIN", {self.legacy_blob}):
            ledger = server_source.migration_ledger(self.repo, self.commits["pre-manifest"])
        self.assertEqual(len(ledger), 9)
        self.assertEqual([name for name, _, additive in ledger if additive],
                         ["migrations/006_dispatch_pauses.sql", "migrations/007_dispatch_pause_resume.sql",
                          "migrations/008_provider_quotas.sql", "migrations/009_captain_briefings.sql"])


class PackageIdentityTest(unittest.TestCase):
    def test_package_uses_committed_pins_and_rejects_either_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            repo = parent / "repo"
            repo.mkdir()
            files = {"server/go.mod": "module test\n\ngo 1.99.8\n",
                     "server/internal/sqlite/schema.sql": "PRAGMA user_version=987;\n",
                     "server/go.sum": "", "server/assets/example": "asset", "requirements.lock": ""}
            for name, content in files.items():
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            git(repo, "init", "-q")
            git(repo, "add", "-A")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                "-c", "commit.gpgsign=false", "commit", "-qm", "release")
            revision = git(repo, "rev-parse", "HEAD")
            binary = parent / "server"
            binary.write_bytes(b"test binary")
            output = parent / "package"
            identity = {"revision": revision, "go": "go1.99.8", "schema": 987,
                        "application_id": 0x50484C58, "os": "linux", "arch": "amd64"}
            check_output = subprocess.check_output

            def run(command, **kwargs):
                if command == [str(binary), "--version"]:
                    return json.dumps(identity)
                return check_output(command, **kwargs)

            with mock.patch.object(server_package, "ROOT", repo), \
                    mock.patch("subprocess.check_output", side_effect=run), redirect_stdout(io.StringIO()):
                for key, mismatch in (("go", "go1.99.9"), ("schema", 988)):
                    with self.subTest(key=key), mock.patch.dict(identity, {key: mismatch}):
                        with self.assertRaisesRegex(ValueError, "does not match its source revision"):
                            server_package.package(binary, output)
                        self.assertFalse(output.exists())
                self.assertTrue(server_package.package(binary, output).is_file())


class ProbeTest(unittest.TestCase):
    def serve(self, routes):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                key = (self.path, self.headers.get("Authorization"))
                status, body = routes.get(key, (404, {}))
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_probe_checks_health_auth_and_rejects_owner_credentials(self):
        routes = {("/health", None): (200, {"status": "ok"}),
                  ("/v1/owner/status", None): (401, {}),
                  ("/v1/flags", "Bearer runner"): (200, []),
                  ("/v1/owner/status", "Bearer runner"): (403, {}),
                  ("/v1/flags", "Bearer owner"): (200, []),
                  ("/v1/owner/status", "Bearer owner"): (200, {})}
        url = self.serve(routes)
        deploy["probe"](url, None, attempts=1)
        deploy["probe"](url, "runner", attempts=1)
        with self.assertRaisesRegex(Refusal, "expected 403"):
            deploy["probe"](url, "owner", attempts=1)

    def test_probe_refuses_unhealthy_or_unauthenticated_services(self):
        unhealthy = self.serve({("/health", None): (503, {"detail": "down"})})
        with self.assertRaisesRegex(Refusal, "/health"):
            deploy["probe"](unhealthy, None, attempts=2, delay=0)
        open_service = self.serve({("/health", None): (200, {"status": "ok"}),
                                   ("/v1/owner/status", None): (200, {})})
        with self.assertRaisesRegex(Refusal, "without credentials"):
            deploy["probe"](open_service, None, attempts=1)


class WorkflowTest(unittest.TestCase):
    def test_deploy_workflow_pins_actions_and_serializes_without_cancelling(self):
        text = (root / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
        uses = re.findall(r"uses:\s*(\S+)", text)
        self.assertTrue(uses)
        for action in uses:
            with self.subTest(action=action):
                self.assertRegex(action, r"@[0-9a-f]{40}$")
        self.assertIn("cancel-in-progress: false", text)
        # Pipefail (explicit bash) and deploy-only serialization.
        self.assertRegex(text, r"defaults:\n  run:\n    shell: bash\n")
        self.assertIn("\n    concurrency:\n      group: deploy-cloud-run\n", text.split("\n  deploy:\n", 1)[1])
        self.assertNotRegex(text, r"(?m)^concurrency:")
        self.assertIn("workflows: [CI]", text)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", text)
        classify, deploy_job = text.split("\n  deploy:\n", 1)
        self.assertIn("needs: classify\n    if: needs.classify.outputs.eligible == 'true'", deploy_job)
        self.assertNotIn("id-token:", classify)
        self.assertNotIn("gcloud ", classify)
        self.assertIn("run-id: ${{ github.event.workflow_run.id }}", classify)
        self.assertIn("merge-multiple: true", classify)
        self.assertIn("CI_RUN_ATTEMPT: ${{ github.event.workflow_run.run_attempt }}", classify)
        self.assertIn("CANDIDATE: ${{ github.event.workflow_run.head_sha }}", classify)
        self.assertIn("id-token: write", text)
        self.assertNotRegex(text, r"secrets\.|credentials_json|OWNER_TOKEN")
        # Deploy, the commit check and the config comparison share the registry-resolved digest.
        self.assertIn("--provenance=false --sbom=false", text)
        self.assertIn('docker buildx imagetools inspect --raw "$ref"', text)
        self.assertNotIn("RepoDigests", text)
        self.assertEqual(text.count("DIGEST: ${{ steps.image.outputs.digest }}"), 2)
        # Declared Google sign-in settings: variables in, Secret Manager names only, same declaration
        # for the deploy flags and the configuration check.
        self.assertIn('--output "$RUNNER_TEMP/declared.json" --flags "$RUNNER_TEMP/declared-flags"', text)
        self.assertIn('mapfile -d \'\' -t declared < "$RUNNER_TEMP/declared-flags"', text)
        self.assertIn('--quiet "${declared[@]}"', text)
        self.assertIn('--declared "$RUNNER_TEMP/declared.json"', text)
        for name in deploy["GOOGLE_VARIABLES"]:
            with self.subTest(variable=name):
                self.assertIn(f"{name}: ${{{{ vars.{name} }}}}", text)


if __name__ == "__main__":
    unittest.main()
