"""Decisions for the Cloud Run deploy workflow (.github/workflows/deploy.yml).

The workflow runs gcloud and docker; this script only reads their JSON output,
the repository's Git history, the deployed HTTP API and the declared Google
sign-in repository variables, and prints `key=value` lines for `$GITHUB_OUTPUT`.
It never prints credentials or environment values (declared non-secret values go
only to files the workflow passes to gcloud), and exits nonzero with an error
when deploying is unsafe.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

if __package__:
    from . import server_source
else:
    import server_source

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
# Repository variables that declare Google sign-in for the deployed service. Secrets are
# Secret Manager names only; their values never pass through GitHub.
GOOGLE_VARIABLES = ("PHALANX_DEPLOY_GOOGLE_CLIENT_ID", "PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS",
                    "PHALANX_DEPLOY_GOOGLE_REDIRECT_URL",
                    "PHALANX_DEPLOY_GOOGLE_CLIENT_SECRET_NAME", "PHALANX_DEPLOY_SESSION_SECRET_NAME")
GOOGLE_CALLBACK = "/operator/auth/google/callback"
SECRET_NAME = re.compile(r"[A-Za-z0-9_-]{1,255}")
ENV_DELIMITERS = ("|", "~", "#", "!", "%")
DEPLOY_INPUTS = (
    "server/Dockerfile", "server/Dockerfile.dockerignore", ".dockerignore", ".gitattributes",
    "server/.gitattributes", "server/go.mod", "server/go.sum", "server/cmd", "server/internal", "server/third_party",
    "server/assets", ".github/workflows", ".github/actions",
    "scripts/cloud_run_deploy.py", "scripts/server_source.py",
)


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


def config_drift(before: dict, after: dict, declaration: dict | None = None) -> list[str]:
    """Names (never values) of settings that differ apart from the image.

    `declaration` (from `google_declaration`) lists the env settings this deploy applies;
    the new revision must equal the previous one with exactly those settings applied.
    """
    expected = declared_revision(before, declaration or {})
    old, new = revision_config(expected), revision_config(after)
    if (declaration or {}).get("env") or (declaration or {}).get("secrets"):
        # gcloud may reorder env entries when it updates some of them.
        for config in (old, new):
            for container in config["spec"].get("containers", []):
                if isinstance(container.get("env"), list):
                    container["env"].sort(key=lambda entry: str(entry.get("name", "")))
    drift = []
    for section in ("annotations", "labels"):
        for key in sorted(set(old[section]) | set(new[section])):
            if old[section].get(key) != new[section].get(key):
                drift.append(f"{section}:{key}")
    for key in sorted(set(old["spec"]) | set(new["spec"])):
        if old["spec"].get(key) != new["spec"].get(key):
            drift.append(f"spec:{key}")
    return drift


def google_declaration(environ: dict, service: dict) -> dict:
    """The Google sign-in env settings the repository variables declare, or none.

    With every variable unset the deploy declares nothing and keeps the service's
    existing settings. Otherwise the client ID and allowed emails are required; the
    redirect URL defaults to the service URL's callback and the secret names to the
    documented Secret Manager names. Errors name variables, never values.
    """
    values = {name: environ.get(name, "").strip() for name in GOOGLE_VARIABLES}
    if not any(values.values()):
        return {"env": {}, "secrets": {}}
    client_id = values["PHALANX_DEPLOY_GOOGLE_CLIENT_ID"]
    emails = values["PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS"]
    if not client_id or not emails:
        raise Refusal("Google sign-in needs both PHALANX_DEPLOY_GOOGLE_CLIENT_ID and "
                      "PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS; unset every PHALANX_DEPLOY_GOOGLE_* "
                      "and PHALANX_DEPLOY_SESSION_SECRET_NAME variable to leave it unmanaged")
    if re.search(r"[\s,]", client_id):
        raise Refusal("PHALANX_DEPLOY_GOOGLE_CLIENT_ID must be one client ID")
    addresses = [address.strip() for address in emails.split(",")]
    if not all(re.fullmatch(r"[^\s@,]+@[^\s@,]+", address) for address in addresses):
        raise Refusal("PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS must be comma-separated email addresses")
    redirect = values["PHALANX_DEPLOY_GOOGLE_REDIRECT_URL"]
    if not redirect:
        service_url = str(service.get("status", {}).get("url", "")).rstrip("/")
        if not service_url:
            raise Refusal("The service has no URL; set PHALANX_DEPLOY_GOOGLE_REDIRECT_URL")
        redirect = service_url + GOOGLE_CALLBACK
    if not re.fullmatch(r"https://[^\s/?#]+" + re.escape(GOOGLE_CALLBACK), redirect):
        raise Refusal(f"PHALANX_DEPLOY_GOOGLE_REDIRECT_URL must be an https URL ending in {GOOGLE_CALLBACK}")
    secrets = {}
    for setting, variable, default in (
            ("PHALANX_GOOGLE_CLIENT_SECRET", "PHALANX_DEPLOY_GOOGLE_CLIENT_SECRET_NAME",
             "phalanx-google-client-secret"),
            ("PHALANX_SESSION_SECRET", "PHALANX_DEPLOY_SESSION_SECRET_NAME", "phalanx-session-secret")):
        name = values[variable] or default
        if not SECRET_NAME.fullmatch(name):
            raise Refusal(f"{variable} must be a Secret Manager secret name, not a secret value")
        secrets[setting] = {"name": name, "version": "latest"}
    return {"env": {"PHALANX_GOOGLE_CLIENT_ID": client_id,
                    "PHALANX_GOOGLE_REDIRECT_URL": redirect,
                    "PHALANX_GOOGLE_ALLOWED_EMAILS": ",".join(addresses)},
            "secrets": secrets}


def declaration_flags(declaration: dict) -> list[str]:
    """gcloud run deploy arguments that apply a declaration; none when it is empty."""
    flags = []
    env = declaration.get("env", {})
    if env:
        text = "".join(f"{name}={value}" for name, value in env.items())
        delimiter = next((d for d in ENV_DELIMITERS if d not in text), None)
        if delimiter is None or "\n" in text:
            raise Refusal("The declared settings cannot be passed to gcloud safely")
        flags.append(f"--update-env-vars=^{delimiter}^"
                     + delimiter.join(f"{name}={value}" for name, value in env.items()))
    secrets = declaration.get("secrets", {})
    if secrets:
        flags.append("--update-secrets=" + ",".join(
            f"{name}={ref['name']}:{ref['version']}" for name, ref in secrets.items()))
    return flags


def declared_revision(revision: dict, declaration: dict) -> dict:
    """`revision` with the declared env settings applied, as Cloud Run records them."""
    env, secrets = declaration.get("env", {}), declaration.get("secrets", {})
    if not env and not secrets:
        return revision
    result = json.loads(json.dumps(revision))
    containers = result.get("spec", {}).get("containers", [])
    if len(containers) != 1:
        raise Refusal("Declared settings need a service with exactly one container")
    declared = set(env) | set(secrets)
    entries = [entry for entry in containers[0].get("env", []) if entry.get("name") not in declared]
    entries += [{"name": name, "value": value} for name, value in env.items()]
    entries += [{"name": name, "valueFrom": {"secretKeyRef": {"key": ref["version"], "name": ref["name"]}}}
                for name, ref in secrets.items()]
    containers[0]["env"] = entries
    return result


def is_ancestor(repo: str, ancestor: str, descendant: str) -> bool:
    return subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", ancestor, descendant],
                          capture_output=True).returncode == 0


def push_eligible(repo: str, push_range: Path, candidate: str) -> bool:
    try:
        before, after = push_range.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError) as error:
        raise Refusal("Cannot read the exact CI push range; see docs/deployment.md") from error
    if (not SHA.fullmatch(before) or not SHA.fullmatch(after) or before == "0" * 40
            or after != candidate or before == after):
        raise Refusal("CI push range is invalid or does not match the CI head; see docs/deployment.md")
    try:
        if (server_source.git(repo, "cat-file", "-t", before).strip() != "commit"
                or server_source.git(repo, "cat-file", "-t", after).strip() != "commit"
                or not is_ancestor(repo, before, after)):
            raise Refusal("CI push range is not a forward commit range; see docs/deployment.md")
        result = subprocess.run(
            ["git", "-C", repo, "diff", "--quiet", "--no-ext-diff", "--no-textconv",
             "--no-renames", before, after, "--", *DEPLOY_INPUTS],
            capture_output=True, timeout=30)
        if result.returncode not in (0, 1):
            raise Refusal("Git could not compare the CI push range; see docs/deployment.md")
    except (OSError, subprocess.SubprocessError) as error:
        raise Refusal("Cannot verify the CI push range in Git; see docs/deployment.md") from error
    return result.returncode == 1


def schema_identity(repo: str, commit: str):
    """Everything that decides which PostgreSQL ledger a server build accepts."""
    try:
        admin = server_source.read_source(repo, commit, server_source.POSTGRES + "admin.go")
        tree = server_source.git(repo, "ls-tree", "-r", commit, "--", server_source.POSTGRES + "migrations")
        sqlite = server_source.read_source(repo, commit, server_source.SQLITE_SCHEMA)
        return (server_source.schema_version(admin), server_source.sqlite_version(sqlite),
                server_source.migration_ledger(admin, tree))
    except (ValueError, subprocess.SubprocessError) as error:
        raise Refusal(f"Cannot prove schema compatibility for {commit}: {error}") from error


def additive_extension(serving, candidate) -> list[str]:
    """Migrations the candidate appends as additive, when the serving build tolerates them.

    The serving build then keeps working on the migrated database, so the pipeline's
    traffic restore stays a compatible rollback. Empty when anything else changed.
    """
    serving_tolerant, served = serving
    candidate_tolerant, wanted = candidate
    if (not serving_tolerant or not candidate_tolerant or len(wanted) <= len(served)
            or wanted[:len(served)] != served or not all(additive for _, _, additive in wanted[len(served):])):
        return []
    return [name.removeprefix("migrations/") for name, _, _ in wanted[len(served):]]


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
    serving = schema_identity(repo, deployed)
    wanted = schema_identity(repo, candidate)
    if serving == wanted:
        return "deploy", "Schema unchanged since the serving commit"
    added = additive_extension(serving[2], wanted[2])
    if added:
        # The candidate refuses to start or report health until the database ledger
        # holds these migrations, so traffic never moves before an operator migrates.
        return "deploy", ("Additive migrations " + ", ".join(added) + " must already be applied; the "
                          "candidate's health check verifies the database and the serving build "
                          "tolerates them for rollback")
    raise Refusal("The candidate needs a different PostgreSQL schema than the database has; "
                  "migrate and deploy through the operator upgrade procedure")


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
    push = commands.add_parser("push")
    push.add_argument("--repo", default=".")
    push.add_argument("--range", type=Path, required=True, help="the successful CI attempt's push range")
    push.add_argument("--candidate", required=True)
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
    config.add_argument("--declared", help="the declaration file written by `declare`")
    declare = commands.add_parser("declare")
    declare.add_argument("--service", required=True, help="the service JSON before deploying")
    declare.add_argument("--output", required=True, help="where to write the declaration JSON")
    declare.add_argument("--flags", required=True,
                         help="where to write NUL-separated gcloud run deploy arguments")
    check = commands.add_parser("probe")
    check.add_argument("--url", required=True)
    check.add_argument("--token-file")
    args = parser.parse_args(argv)
    try:
        if args.command == "serving":
            print(f"revision={serving_revision(load(args.service))}")
        elif args.command == "tag-url":
            print(f"url={tag_url(load(args.service), args.tag, args.revision)}")
        elif args.command == "push":
            eligible = push_eligible(args.repo, args.range, args.candidate)
            print(f"eligible={'true' if eligible else 'false'}")
            if not eligible:
                print("::notice::No Cloud Run inputs changed in this main push.", file=sys.stderr)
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
            drift = config_drift(load(args.before), after, load(args.declared) if args.declared else None)
            if drift:
                raise Refusal("The new revision changed configuration: " + ", ".join(drift))
        elif args.command == "declare":
            declaration = google_declaration(dict(os.environ), load(args.service))
            flags = declaration_flags(declaration)
            Path(args.output).write_text(json.dumps(declaration), encoding="utf-8")
            Path(args.flags).write_bytes(b"".join(flag.encode() + b"\0" for flag in flags))
            print(f"google={'declared' if flags else 'unmanaged'}")
        else:
            token = Path(args.token_file).read_text(encoding="utf-8").strip() if args.token_file else None
            probe(args.url, token or None)
    except Refusal as refusal:
        print(f"::error::{refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
