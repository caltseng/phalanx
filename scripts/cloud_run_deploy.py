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
MAINTENANCE = "PHALANX_MAINTENANCE_"
EPOCH = MAINTENANCE + "AUDIT_EPOCH"
CPU_IDLE = "run.googleapis.com/cpu-throttling"
REVISION_MIN = "autoscaling.knative.dev/minScale"
SERVICE_MIN = "run.googleapis.com/minScale"
SERVICE_SCALING = (SERVICE_MIN, "run.googleapis.com/maxScale",
                   "run.googleapis.com/scalingMode", "run.googleapis.com/manualInstanceCount")
PROJECT_ID = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
MAX_EPOCH = 2**63 - 1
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

    The new revision must equal the previous one with exactly the declaration applied.
    """
    expected = declared_revision(before, declaration or {})
    old, new = revision_config(expected), revision_config(after)
    if (declaration or {}).get("annotations") == {CPU_IDLE: "true", REVISION_MIN: None}:
        # Cloud Run can represent the requested defaults by omitting the annotations.
        new["annotations"].setdefault(CPU_IDLE, "true")
        if new["annotations"].get(REVISION_MIN) == "0":
            del new["annotations"][REVISION_MIN]
    if (declaration or {}).get("env") or (declaration or {}).get("secrets"):
        # gcloud may reorder env entries when it updates some of them.
        for config in (old, new):
            for container in config["spec"].get("containers", []):
                if isinstance(container.get("env"), list):
                    container["env"].sort(key=lambda entry: str(entry.get("name", "")))
    return [f"{section}:{key}" for section in ("annotations", "labels", "spec")
            for key in sorted(set(old[section]) | set(new[section]))
            if old[section].get(key) != new[section].get(key)]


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


def revision_env(revision: dict) -> dict:
    containers = revision.get("spec", {}).get("containers", [])
    if len(containers) != 1:
        raise Refusal("Maintenance rollout requires exactly one container")
    return {entry["name"]: entry.get("value") for entry in containers[0].get("env", [])}


def epoch_value(value) -> int:
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]{1,19}", str(value)):
        raise Refusal("Audit epoch must be a nonnegative signed 64-bit integer")
    epoch = int(value)
    if epoch > MAX_EPOCH:
        raise Refusal("Audit epoch must be a nonnegative signed 64-bit integer")
    return epoch


def next_epoch(service: dict, env: dict, floor: int | str = 0) -> str:
    template = service.get("spec", {}).get("template")
    latest = revision_env(template) if template is not None else {}
    high_water = max(epoch_value(floor), epoch_value(env.get(EPOCH, 0)),
                     epoch_value(latest.get(EPOCH, 0)))
    if high_water == MAX_EPOCH:
        raise Refusal("Audit epoch exhausted")
    return str(max(time.time_ns() // 1_000_000, high_water + 1))


def ordinary_epoch(service: dict, before: dict, floor: str | None) -> dict:
    template = service.get("spec", {}).get("template", before)
    if floor is None and not any(
            entry["name"].startswith(MAINTENANCE)
            for revision in (before, template)
            for container in revision.get("spec", {}).get("containers", [])
            for entry in container.get("env", [])):
        return {}
    env = revision_env(before)
    latest = revision_env(template)
    # Traffic rollback does not reset the template used by gcloud deploy.
    settings = {key for key in env.keys() | latest.keys() if key.startswith(MAINTENANCE) and key != EPOCH}
    if any(env.get(key) != latest.get(key) for key in settings):
        raise Refusal("Serving and template maintenance settings differ; reconcile the rollout first")
    if env.get(MAINTENANCE + "MODE") != "external":
        if floor is not None:
            raise Refusal("--epoch-floor requires a serving external-maintenance revision")
        return {}
    if (serving_revision(service) != before.get("metadata", {}).get("name")
            or env.get(MAINTENANCE + "RECEIVER") != "1" or not epoch_value(env.get(EPOCH))):
        raise Refusal("External maintenance needs the actual serving revision with receiver and positive audit epoch")
    old_annotations = before.get("metadata", {}).get("annotations", {})
    new_annotations = template.get("metadata", {}).get("annotations", {})
    if any(old_annotations.get(key) != new_annotations.get(key) for key in (CPU_IDLE, REVISION_MIN)):
        raise Refusal("Serving and template billing or revision minimum differ; reconcile the rollout first")
    return {EPOCH: next_epoch(service, env, floor if floor is not None else 0)}


def service_scaling(service: dict) -> dict:
    annotations = service.get("metadata", {}).get("annotations", {})
    settings = {key: annotations.get(key) for key in SERVICE_SCALING}
    settings[SERVICE_MIN] = settings[SERVICE_MIN] or "0"
    settings["run.googleapis.com/scalingMode"] = settings["run.googleapis.com/scalingMode"] or "auto"
    return settings


def verify_service(before: dict, after: dict, declaration: dict) -> None:
    expected = service_scaling(before)
    if "service_min" in declaration:
        expected[SERVICE_MIN] = declaration["service_min"]
    observed = service_scaling(after)
    drift = [key for key in expected if expected[key] != observed[key]]
    if before.get("status", {}).get("url") != after.get("status", {}).get("url"):
        drift.append("status:url")
    if drift:
        raise Refusal("Cloud Run service configuration drift: " + ", ".join(drift))


def warm_baseline(service: dict, revision: dict) -> str:
    previous = serving_revision(service)
    if previous != revision.get("metadata", {}).get("name"):
        raise Refusal("Baseline revision is not the recorded 100% traffic revision")
    scaling = service_scaling(service)
    if scaling["run.googleapis.com/scalingMode"] != "auto" or scaling["run.googleapis.com/manualInstanceCount"]:
        raise Refusal("Maintenance rollout requires automatic service scaling")
    annotations = revision.get("metadata", {}).get("annotations", {})
    minimums = (scaling[SERVICE_MIN], annotations.get(REVISION_MIN, "0"))
    if (annotations.get(CPU_IDLE) != "false"
            or not all(re.fullmatch(r"[0-9]{1,9}", str(value)) for value in minimums)
            or max(map(int, minimums)) < 1):
        raise Refusal("Baseline requires always-allocated CPU and a warm service or revision minimum")
    return previous


def maintenance_rollout(request: dict, service: dict, before: dict, project: str) -> dict:
    phase = request.get("phase")
    fields = {"phase", "queue", "task_identity", "scheduler_identity"}
    if phase != "receiver-only":
        fields.add("epoch_floor")
    if phase not in ("receiver-only", "external-warm", "external-request") or request.keys() != fields:
        raise Refusal("Invalid maintenance rollout phase or declaration fields")
    warm_baseline(service, before)
    current = revision_env(before)
    # The hosted api image defaults to PostgreSQL when Cloud Run has no override.
    if current.get("PHALANX_STORAGE", "postgres") != "postgres":
        raise Refusal("Maintenance rollout requires PostgreSQL storage")
    mode = "receiver-only" if phase == "receiver-only" else "external"
    audience = service.get("status", {}).get("url", "")
    if not re.fullmatch(r"https://(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+run\.app", audience):
        raise Refusal("Maintenance requires the canonical run.app service origin")
    if not re.fullmatch(PROJECT_ID, project) or not re.fullmatch(
            rf"projects/{re.escape(project)}/locations/[a-z][a-z0-9-]*[a-z0-9]/queues/[A-Za-z0-9-]{{1,100}}",
            str(request["queue"])):
        raise Refusal("Maintenance requires a same-project Cloud Tasks queue resource name")
    identities = []
    for field in ("task_identity", "scheduler_identity"):
        match = re.fullmatch(
            rf"({PROJECT_ID}@{re.escape(project)}\.iam\.gserviceaccount\.com)=([0-9]{{1,255}})",
            str(request[field]))
        if not match:
            raise Refusal(f"{field} must be a same-project service account email=numeric-subject")
        identities.append(match.groups())
    if any(a == b for a, b in zip(*identities)):
        raise Refusal("Task and Scheduler identities must be distinct")
    env = {MAINTENANCE + key: value for key, value in (
        ("RECEIVER", "1"), ("MODE", mode), ("AUDIENCE", audience), ("QUEUE", request["queue"]),
        ("TASK_IDENTITY", request["task_identity"]), ("SCHEDULER_IDENTITY", request["scheduler_identity"]))}
    if phase == "receiver-only":
        if (current.get(MAINTENANCE + "RECEIVER", "") not in ("", "0")
                or any(value != "" for key, value in current.items()
                       if key.startswith(MAINTENANCE) and key != MAINTENANCE + "RECEIVER")):
            raise Refusal("Receiver-first rollout requires a baseline with maintenance disabled")
    else:
        predecessor = "receiver-only" if phase == "external-warm" else "external"
        expected = env | {MAINTENANCE + "MODE": predecessor}
        if any(current.get(key) != value for key, value in expected.items()):
            raise Refusal(f"Rollout requires {predecessor} with unchanged queue, audience and sender identities")
        if phase == "external-request" and not epoch_value(current.get(EPOCH)):
            raise Refusal("External warm baseline requires a positive audit epoch")
        env[EPOCH] = next_epoch(service, current, request["epoch_floor"])
    result = {"env": env}
    if phase == "external-request":
        result.update(annotations={CPU_IDLE: "true", REVISION_MIN: None}, service_min="0")
    return result


def rollback_plan(service: dict, before: dict) -> dict:
    previous = warm_baseline(service, before)
    if revision_env(before).get(MAINTENANCE + "MODE") not in (None, "", "receiver-only"):
        raise Refusal("Rollback requires a recorded loop-enabled revision")
    digest = before.get("status", {}).get("imageDigest", "")
    if not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", digest):
        raise Refusal("Rollback requires the recorded immutable image digest")
    return {"image": digest, "revision": previous,
            "service_flags": ["--min=" + service_scaling(service)[SERVICE_MIN]],
            "traffic_flags": ["--to-revisions=" + previous + "=100"]}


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
    if declaration.get("annotations") == {CPU_IDLE: "true", REVISION_MIN: None}:
        flags.extend(("--cpu-throttling", "--min-instances=default"))
    return flags


def declared_revision(revision: dict, declaration: dict) -> dict:
    """`revision` with the declared env settings applied, as Cloud Run records them."""
    env, secrets = declaration.get("env", {}), declaration.get("secrets", {})
    annotations = declaration.get("annotations", {})
    if not env and not secrets and not annotations:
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
    settings = result.setdefault("metadata", {}).setdefault("annotations", {})
    for key, value in annotations.items():
        if value is None:
            settings.pop(key, None)
        else:
            settings[key] = value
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
    """The logical SQLite declaration and PostgreSQL ledger of a server build."""
    try:
        sqlite = server_source.read_source(repo, commit, server_source.SQLITE_SCHEMA)
        return (server_source.sqlite_version(sqlite), sqlite,
                server_source.migration_ledger(repo, commit))
    except (ValueError, subprocess.SubprocessError) as error:
        raise Refusal(f"Cannot prove schema compatibility for {commit}: {error}") from error


def additive_extension(served, wanted) -> list[str]:
    """Migrations the candidate appends as additive, when the serving build tolerates them.

    The serving build then keeps working on the migrated database, so the pipeline's
    traffic restore stays a compatible rollback. Empty when anything else changed.
    """
    if (len(wanted) <= len(served) or wanted[:len(served)] != served
            or not all(additive for _, _, additive in wanted[len(served):])):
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
    before, serving_sqlite, serving_ledger = schema_identity(repo, deployed)
    after, wanted_sqlite, wanted_ledger = schema_identity(repo, candidate)
    if serving_sqlite == wanted_sqlite and serving_ledger == wanted_ledger:
        return "deploy", "Schema unchanged since the serving commit"
    added = additive_extension(serving_ledger, wanted_ledger)
    try:
        sqlite_compatible = serving_sqlite == wanted_sqlite or (
            added and server_source.sqlite_additive_extension(repo, deployed, candidate, before, after))
    except subprocess.SubprocessError as error:
        raise Refusal("Cannot prove the reviewed SQLite upgrade; "
                      "deploy through the operator upgrade procedure") from error
    if added and sqlite_compatible:
        # The candidate refuses to start or report health until the database ledger
        # holds these migrations, so traffic never moves before an operator migrates.
        return "deploy", ("Additive migrations " + ", ".join(added) + " must already be applied; the "
                          "candidate's health check verifies the database and the serving build "
                          "tolerates them for rollback")
    raise Refusal("The candidate needs a different PostgreSQL or logical SQLite schema; "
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
    service_check = commands.add_parser("service-config")
    service_check.add_argument("--before", required=True)
    service_check.add_argument("--after", required=True)
    service_check.add_argument("--declared")
    service_check.add_argument("--serving", help="revision expected to receive 100%% of traffic")
    rollback = commands.add_parser("rollback-plan")
    rollback.add_argument("--service", required=True)
    rollback.add_argument("--before", required=True)
    declare = commands.add_parser("declare")
    declare.add_argument("--service", required=True, help="the service JSON before deploying")
    declare.add_argument("--before", help="the revision serving 100%% of traffic")
    declare.add_argument("--rollout", help="reviewed one-time maintenance rollout JSON")
    declare.add_argument("--project", help="Cloud Run service project for --rollout")
    declare.add_argument("--epoch-floor", help="recorded high-water mark for an external-mode repair")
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
        elif args.command == "service-config":
            before, after = load(args.before), load(args.after)
            verify_service(before, after, load(args.declared) if args.declared else {})
            if args.serving and serving_revision(after) != args.serving:
                raise Refusal("The expected revision is not receiving all traffic")
        elif args.command == "rollback-plan":
            print(json.dumps(rollback_plan(load(args.service), load(args.before))))
        elif args.command == "declare":
            service = load(args.service)
            declaration = google_declaration(dict(os.environ), service)
            google = bool(declaration["env"])
            if args.rollout:
                if not args.before or not args.project or args.epoch_floor is not None:
                    raise Refusal("--rollout requires --before and --project; put epoch_floor in the rollout file")
                if google:
                    raise Refusal("Rollout must not also change Google sign-in")
                declaration = maintenance_rollout(load(args.rollout), service, load(args.before), args.project)
            elif args.before:
                if args.epoch_floor is not None and google:
                    raise Refusal("Epoch repair must not also change Google sign-in")
                declaration["env"].update(ordinary_epoch(service, load(args.before), args.epoch_floor))
            elif args.epoch_floor is not None:
                raise Refusal("--epoch-floor requires --before")
            flags = declaration_flags(declaration)
            Path(args.output).write_text(json.dumps(declaration), encoding="utf-8")
            Path(args.flags).write_bytes(b"".join(flag.encode() + b"\0" for flag in flags))
            print(f"google={'declared' if google else 'unmanaged'}")
        else:
            token = Path(args.token_file).read_text(encoding="utf-8").strip() if args.token_file else None
            probe(args.url, token or None)
    except Refusal as refusal:
        print(f"::error::{refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
