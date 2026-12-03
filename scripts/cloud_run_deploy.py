"""Decisions for the Cloud Run deploy workflow (.github/workflows/deploy.yml).

The workflow runs gcloud and docker; this script only reads their JSON output,
the repository's Git history and the deployed HTTP API, and prints
`key=value` lines for `$GITHUB_OUTPUT`. It never prints credentials or
environment values, and exits nonzero with an error when deploying is unsafe.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

SHA = re.compile(r"[0-9a-f]{40}")
# Revision metadata that legitimately differs between otherwise identical revisions.
VOLATILE_ANNOTATIONS = {
    "run.googleapis.com/operation-id", "run.googleapis.com/client-name",
    "run.googleapis.com/client-version",
}
CONFIG_ANNOTATION_PREFIXES = ("autoscaling.knative.dev/", "run.googleapis.com/")
SYSTEM_LABEL_PREFIXES = ("serving.knative.dev/", "cloud.googleapis.com/", "run.googleapis.com/",
                         "client.knative.dev/")
IMAGE_MANIFESTS = {"application/vnd.oci.image.manifest.v1+json",
                   "application/vnd.docker.distribution.manifest.v2+json"}
IMAGE_INDEXES = {"application/vnd.oci.image.index.v1+json",
                 "application/vnd.docker.distribution.manifest.list.v2+json"}


class Refusal(Exception):
    pass


def serving_revision(service: dict) -> str:
    """The one revision receiving all traffic; anything else needs an operator."""
    serving = [entry for entry in service.get("status", {}).get("traffic", [])
               if entry.get("percent")]
    if len(serving) != 1 or serving[0].get("percent") != 100 or not serving[0].get("revisionName"):
        raise Refusal("Traffic is split or unassigned; an operator must settle it on one revision first")
    return serving[0]["revisionName"]


def tag_url(service: dict, tag: str, revision: str) -> str:
    for entry in service.get("status", {}).get("traffic", []):
        if entry.get("tag") == tag:
            if entry.get("revisionName") != revision or not entry.get("url"):
                raise Refusal(f"Tag {tag} does not address revision {revision}")
            return entry["url"]
    raise Refusal(f"Tag {tag} is missing from the service")


def image_digest(raw: bytes, image: str, platform: tuple[str, str] = ("linux", "amd64")) -> str:
    """The pushed image manifest digest that Cloud Run records for a revision.

    `raw` is the registry's exact manifest for the pushed tag. Cloud Run pins the
    platform image manifest, not an index wrapping it with attestations.
    """
    manifest = json.loads(raw)
    media_type = manifest.get("mediaType", "")
    if media_type in IMAGE_MANIFESTS:
        return f"{image}@sha256:{hashlib.sha256(raw).hexdigest()}"
    if media_type not in IMAGE_INDEXES:
        raise Refusal(f"The pushed tag has an unsupported manifest type: {media_type or 'missing'}")
    matches = [entry.get("digest", "") for entry in manifest.get("manifests", [])
               if entry.get("mediaType") in IMAGE_MANIFESTS
               and (entry.get("platform", {}).get("os"),
                    entry.get("platform", {}).get("architecture")) == platform]
    if len(matches) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", matches[0]):
        raise Refusal(f"The pushed index has no single {'/'.join(platform)} image manifest")
    return f"{image}@{matches[0]}"


def revision_config(revision: dict) -> dict:
    metadata = revision.get("metadata", {})
    spec = json.loads(json.dumps(revision.get("spec", {})))
    for container in spec.get("containers", []):
        container.pop("image", None)
    annotations = {key: value for key, value in metadata.get("annotations", {}).items()
                   if key.startswith(CONFIG_ANNOTATION_PREFIXES) and key not in VOLATILE_ANNOTATIONS}
    labels = {key: value for key, value in metadata.get("labels", {}).items()
              if not key.startswith(SYSTEM_LABEL_PREFIXES)}
    return {"spec": spec, "annotations": annotations, "labels": labels}


def config_drift(before: dict, after: dict) -> list[str]:
    """Names (never values) of settings that differ apart from the image."""
    old, new = revision_config(before), revision_config(after)
    drift = []
    for section in ("annotations", "labels"):
        for key in sorted(set(old[section]) | set(new[section])):
            if old[section].get(key) != new[section].get(key):
                drift.append(f"{section}:{key}")
    for key in sorted(set(old["spec"]) | set(new["spec"])):
        if old["spec"].get(key) != new["spec"].get(key):
            drift.append(f"spec:{key}")
    return drift


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True,
                          text=True).stdout


def is_ancestor(repo: str, ancestor: str, descendant: str) -> bool:
    return subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", ancestor, descendant],
                          capture_output=True).returncode == 0


def schema_identity(repo: str, commit: str) -> list[str]:
    """Everything that decides which PostgreSQL ledger a server build accepts."""
    identity = git(repo, "ls-tree", "-r", commit, "--", "server/internal/postgres/migrations").splitlines()
    admin = git(repo, "show", f"{commit}:server/internal/postgres/admin.go").splitlines()
    store = git(repo, "show", f"{commit}:server/internal/sqlite/store.go").splitlines()
    identity += [line.strip() for line in admin
                 if line.startswith("const SchemaVersion") or '"migrations/' in line]
    identity += [line.strip() for line in store if line.startswith("const SchemaVersion")]
    return identity


def plan(repo: str, deployed: str, candidate: str) -> tuple[str, str]:
    if not SHA.fullmatch(candidate):
        raise Refusal("Candidate is not a full commit SHA")
    if not SHA.fullmatch(deployed) or subprocess.run(
            ["git", "-C", repo, "cat-file", "-e", f"{deployed}^{{commit}}"],
            capture_output=True).returncode != 0:
        raise Refusal("The serving image does not report a known commit, so schema compatibility "
                      "cannot be proven; deploy once through the operator upgrade procedure")
    if deployed == candidate:
        return "skip", "The candidate is already serving"
    if is_ancestor(repo, candidate, deployed):
        return "skip", "A newer commit is already serving"
    if schema_identity(repo, deployed) != schema_identity(repo, candidate):
        raise Refusal("The candidate needs a different PostgreSQL schema than the database has; "
                      "migrate and deploy through the operator upgrade procedure")
    return "deploy", "Schema unchanged since the serving commit"


def request(url: str, token: str | None = None) -> tuple[int, bytes]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read()


def probe(base: str, token: str | None, attempts: int = 10, delay: float = 6) -> None:
    base = base.rstrip("/")
    for attempt in range(1, attempts + 1):
        try:
            status, body = request(base + "/health")
            if status == 200 and json.loads(body).get("status") == "ok":
                break
        except (OSError, ValueError):
            status = "unreachable"
        if attempt == attempts:
            raise Refusal(f"/health did not report ok (last status {status})")
        time.sleep(delay)
    checks = [("/v1/owner/status", None, 401)]
    if token:
        # The probe credential must read the board but must not be the owner token.
        checks += [("/v1/flags", token, 200), ("/v1/owner/status", token, 403)]
    for path, credential, expected in checks:
        status, _ = request(base + path, credential)
        if status != expected:
            kind = "with the probe credential" if credential else "without credentials"
            raise Refusal(f"GET {path} {kind} returned {status}, expected {expected}")


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serving = commands.add_parser("serving")
    serving.add_argument("--service", required=True)
    url = commands.add_parser("tag-url")
    url.add_argument("--service", required=True)
    url.add_argument("--tag", required=True)
    url.add_argument("--revision", required=True)
    decide = commands.add_parser("plan")
    decide.add_argument("--repo", default=".")
    decide.add_argument("--deployed-build", required=True, help="the serving image's --version JSON")
    decide.add_argument("--candidate", required=True)
    digest = commands.add_parser("digest")
    digest.add_argument("--manifest", required=True, help="the pushed tag's raw registry manifest")
    digest.add_argument("--image", required=True)
    config = commands.add_parser("config")
    config.add_argument("--before", required=True)
    config.add_argument("--after", required=True)
    config.add_argument("--image", required=True)
    check = commands.add_parser("probe")
    check.add_argument("--url", required=True)
    check.add_argument("--token-file")
    args = parser.parse_args(argv)
    try:
        if args.command == "serving":
            print(f"revision={serving_revision(load(args.service))}")
        elif args.command == "tag-url":
            print(f"url={tag_url(load(args.service), args.tag, args.revision)}")
        elif args.command == "plan":
            try:
                deployed = str(load(args.deployed_build).get("revision", ""))
            except (OSError, ValueError, AttributeError):
                deployed = ""
            action, reason = plan(args.repo, deployed, args.candidate)
            print(f"action={action}")
            print(f"reason={reason}")
        elif args.command == "digest":
            try:
                raw = Path(args.manifest).read_bytes()
                print(f"digest={image_digest(raw, args.image)}")
            except (OSError, ValueError, AttributeError) as error:
                raise Refusal(f"The pushed manifest is unreadable: {type(error).__name__}") from error
        elif args.command == "config":
            after = load(args.after)
            if after.get("status", {}).get("imageDigest") != args.image:
                raise Refusal("The new revision does not run the pushed image digest")
            drift = config_drift(load(args.before), after)
            if drift:
                raise Refusal("The new revision changed configuration: " + ", ".join(drift))
        else:
            token = Path(args.token_file).read_text(encoding="utf-8").strip() if args.token_file else None
            probe(args.url, token or None)
    except Refusal as refusal:
        print(f"::error::{refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
