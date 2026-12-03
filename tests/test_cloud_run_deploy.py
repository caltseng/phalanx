import hashlib
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import threading
import unittest

root = Path(__file__).resolve().parents[1]
deploy = runpy.run_path(str(root / "scripts" / "cloud_run_deploy.py"))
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


class PlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.repo = Path(cls.directory.name)
        git(cls.repo, "init", "-q")
        git(cls.repo, "config", "user.email", "test@example.com")
        git(cls.repo, "config", "user.name", "Test")
        git(cls.repo, "config", "commit.gpgsign", "false")
        for relative in ("server/internal/postgres/admin.go", "server/internal/sqlite/store.go",
                         "server/internal/postgres/migrations/001_schema26.sql"):
            source = root / relative
            target = cls.repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
        cls.commits = {"base": cls.commit("base")}
        (cls.repo / "server/internal/postgres/admin.go").write_text(
            (root / "server/internal/postgres/admin.go").read_text(encoding="utf-8") + "\n// unrelated\n",
            encoding="utf-8")
        cls.commits["code"] = cls.commit("code")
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
        with self.assertRaisesRegex(Refusal, "different PostgreSQL schema"):
            self.plan(self.commits["code"], self.commits["schema"])
        for deployed in ("unversioned", "f" * 40, ""):
            with self.subTest(deployed=deployed), self.assertRaisesRegex(Refusal, "known commit"):
                self.plan(deployed, self.commits["code"])

    def test_schema_identity_tracks_the_real_migration_list(self):
        identity = deploy["schema_identity"](str(root), git(root, "rev-parse", "HEAD"))
        self.assertTrue(any(re.match(r"const SchemaVersion = \d+", line) for line in identity))
        self.assertTrue(any('"migrations/001_schema26.sql"' in line for line in identity))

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
        self.assertIn("id-token: write", text)
        self.assertNotRegex(text, r"secrets\.|credentials_json|OWNER_TOKEN")
        # Deploy, the commit check and the config comparison share the registry-resolved digest.
        self.assertIn("--provenance=false --sbom=false", text)
        self.assertIn('docker buildx imagetools inspect --raw "$ref"', text)
        self.assertNotIn("RepoDigests", text)
        self.assertEqual(text.count("DIGEST: ${{ steps.image.outputs.digest }}"), 2)
        cleanup = text.split("- name: Delete the unpromoted revision", 1)[1].split("- name:", 1)[0]
        self.assertIn("steps.promote.outcome != 'success'", cleanup)
        self.assertIn("steps.deploy.outputs.revision != steps.before.outputs.revision", cleanup)
        self.assertLess(text.index("- name: Remove the candidate tag"),
                        text.index("- name: Delete the unpromoted revision"))


if __name__ == "__main__":
    unittest.main()
