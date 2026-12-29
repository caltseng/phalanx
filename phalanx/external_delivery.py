"""Record work for a checked_in item that was merged outside a Phalanx writer."""

import os
import re
import subprocess

from .api_client import quote_segment as _q
from .github import GitHubClient, github_repository

PULL_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]{0,9})/?")


class ExternalDeliveryError(ValueError):
    pass


def github_token():
    token = os.environ.get("PHALANX_GITHUB_TOKEN")
    if not token:
        try:
            auth = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"],
                                  capture_output=True, text=True, timeout=10, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            raise ExternalDeliveryError(
                "Sign in with gh or set PHALANX_GITHUB_TOKEN to verify the merged PR") from error
        token = auth.stdout.strip()
    if not token:
        raise ExternalDeliveryError("GitHub authentication did not provide a token to verify the merged PR")
    return token


def record_external_delivery(api, item_id, pr_url, reason, *, base_branch=None, execution_id=None,
                             version=None, repair=False, captain_id=None, github_client=None):
    """Verify ``pr_url`` merged the item's work on GitHub, then record checked_in delivery.

    ``base_branch`` is the repository's base; the item's own target_branch takes precedence.
    ``github_client(owner, name)`` defaults to an authenticated :class:`GitHubClient`.
    """
    if (execution_id is None) != (version is None):
        raise ExternalDeliveryError("Specify both --execution and --version to pin an inspected execution")
    match = PULL_URL.fullmatch(pr_url.strip())
    if match is None:
        raise ExternalDeliveryError("Expected a https://github.com/OWNER/REPO/pull/NUMBER URL")
    item = api(f"/v1/items/{_q(item_id)}")
    execution = item["execution"]
    if execution_id is None:
        execution_id, version = execution["id"], execution["version"]
    if item.get("target") != "checked_in":
        raise ExternalDeliveryError("External delivery only records a checked_in target")
    remotes = {entry["id"]: entry["remote"] for entry in api("/v1/repositories")}
    repository = github_repository(remotes.get(item["repository_id"], ""))
    if repository is None:
        raise ExternalDeliveryError(f"{item['repository_id']} has no registered github.com remote")
    if match[1].lower() != repository:
        raise ExternalDeliveryError(f"{pr_url} belongs to another repository; the item's repository is {repository}")
    target = item.get("target_branch") or base_branch
    if not target:
        raise ExternalDeliveryError("Name the repository base branch; the item sets no target_branch")
    owner, name = repository.split("/")
    github = (github_client or (lambda o, n: GitHubClient(o, n, token=github_token())))(owner, name)
    pull = github.get_pull_request(int(match[2]))
    if not pull.merged or pull.state != "closed" or not pull.merge_commit_sha or not pull.merged_at:
        raise ExternalDeliveryError(f"{pr_url} is not merged on GitHub")
    if pull.draft:
        raise ExternalDeliveryError(f"{pr_url} is a draft")
    if pull.base_ref != target:
        raise ExternalDeliveryError(f"{pr_url} merged into {pull.base_ref}, not the item's target branch {target}")
    body = {"expected_version": version, "reason": reason, "repair": repair, "target_base": target, "pr": {
        "number": pull.number, "state": pull.state, "merged": True, "draft": pull.draft,
        "head_ref": pull.head_ref, "head_sha": pull.head_sha, "base_ref": pull.base_ref,
        "base_sha": pull.base_sha, "merge_commit": pull.merge_commit_sha, "merged_at": pull.merged_at}}
    if captain_id is not None:
        body["captain_id"] = captain_id
    return api(f"/v1/items/{_q(item_id)}/executions/{_q(execution_id)}/external-delivery",
               body=body, key=f"external-delivery-{execution_id}-{version}")
