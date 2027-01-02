"""Merge a sandboxed writer's reviewed PR with the host's gh access, when the owner allowed it.

The server holds the owner's permission, the writer's request and every Phalanx gate. This module adds
GitHub's gates, claims the request (the server re-reads authority, stops and holds then), and sends one
merge pinned to the exact head. It reads nothing from the sandbox and gives it no credential.
"""

import json
from pathlib import Path
import re

from .api_client import APIError, quote_segment as _q, repository_remotes
from .charter import ShiftError
from .file_lock import wait_file_lock
from .github import github_repository
from .issue_closure import delivered_issue_snapshot
from .publication import (RETRY_TRIGGER, PublicationBlocked, PublicationRefused, PublicationUnavailable, _clean,
                          run_gh)
from .transitions import item_branch, item_digest

ROUTE = "/v1/merge-authorizations"
_PULL = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]*)", re.IGNORECASE)
QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    squashMergeAllowed mergeCommitAllowed rebaseMergeAllowed
    pullRequest(number: $number) {
      state isDraft isCrossRepository headRefName headRefOid baseRefName mergeable mergeStateStatus
      reviewDecision viewerCanMergeAsAdmin
      autoMergeRequest { enabledAt } mergeQueueEntry { id } mergedBy { login } mergeCommit { oid }
      commits(last: 1) { nodes { commit { oid message statusCheckRollup { state } } } }
      latestOpinionatedReviews(first: 100) { pageInfo { hasNextPage } nodes { state } }
      reviewThreads(first: 100) { pageInfo { hasNextPage } nodes { isResolved } }
    }
  }
}"""


class _Merged(Exception):
    """GitHub already shows this PR merged, so there is nothing left to send."""

    def __init__(self, pull, viewer):
        super().__init__()
        self.pull, self.viewer = pull, viewer


def _read_pull(gh, repository, number):
    owner, name = repository.split("/")
    data = json.loads(gh("api", "graphql", "--input", "-", body={
        "query": QUERY, "variables": {"owner": owner, "name": name, "number": number}}))
    if data.get("errors"):
        raise PublicationUnavailable("GitHub could not report every merge gate")
    rules = data["data"]["repository"]
    return rules, rules["pullRequest"], data["data"]["viewer"]["login"]


def _verify(gh, repository, number, request, branch, base):
    """Return the merge method, or refuse unless every GitHub gate passes for exactly this head."""
    rules, pull, viewer = _read_pull(gh, repository, number)
    if pull["state"] == "MERGED":
        raise _Merged(pull, viewer)
    head = request["head"]
    if pull["mergeable"] == "UNKNOWN":
        raise PublicationUnavailable("GitHub is still computing whether this PR can merge")
    commit = pull["commits"]["nodes"][0]["commit"]
    reviews, threads = pull["latestOpinionatedReviews"], pull["reviewThreads"]
    checks = (commit["statusCheckRollup"] or {}).get("state")
    for passed, reason in (
        (pull["state"] == "OPEN" and not pull["isDraft"], "the PR is not open and ready"),
        (pull["headRefOid"] == head == commit["oid"], f"the PR head is {pull['headRefOid']}, not {head}"),
        (pull["headRefName"] == branch and not pull["isCrossRepository"], "the PR is not from the item's branch"),
        (pull["baseRefName"] == base, f"the PR targets {pull['baseRefName']}, not {base}"),
        (checks == "SUCCESS", f"checks are {checks or 'unknown'}, not SUCCESS"),
        (pull["reviewDecision"] in (None, "APPROVED"), f"the GitHub review decision is {pull['reviewDecision']}"),
        (not reviews["pageInfo"]["hasNextPage"] and not threads["pageInfo"]["hasNextPage"],
         "there is more review feedback than this command can verify"),
        (all(row["state"] != "CHANGES_REQUESTED" for row in reviews["nodes"]), "a reviewer requested changes"),
        (all(row["isResolved"] for row in threads["nodes"]), "a review thread is unresolved"),
        (pull["autoMergeRequest"] is None and pull["mergeQueueEntry"] is None,
         "auto-merge or a merge queue entry is active"),
        # A credential that can skip protection would turn a failed gate into a merge.
        (pull["viewerCanMergeAsAdmin"] is False, "this host's gh account can bypass branch protection"),
        (pull["mergeable"] == "MERGEABLE" and pull["mergeStateStatus"] in ("CLEAN", "HAS_HOOKS"),
         f"GitHub reports merge state {pull['mergeStateStatus']} ({pull['mergeable']})"),
    ):
        if not passed:
            raise PublicationRefused(f"Not merged: {reason}")
    issue = request.get("source_issue")
    if issue and not delivered_issue_snapshot(commit["message"], issue["repository"], issue["number"],
                                              error=PublicationUnavailable):
        raise PublicationRefused("Not merged: the head commit lacks its source-issue delivery trailers")
    for method, allowed in (("squash", "squashMergeAllowed"), ("merge", "mergeCommitAllowed"),
                            ("rebase", "rebaseMergeAllowed")):
        if rules[allowed]:
            return method
    raise PublicationRefused("Not merged: the repository allows no merge method")


def _merge(gh, repository, number, head, method):
    """Send the one SHA-bound merge. After an unclear reply, believe only what GitHub shows."""
    try:
        reply = json.loads(gh("api", "--method", "PUT", f"repos/{repository}/pulls/{number}/merge", "--input", "-",
                              body={"sha": head, "merge_method": method}))
        if reply.get("merged") is True:
            return reply["sha"]
        raise PublicationUnavailable("GitHub did not confirm the merge")
    except (ShiftError, KeyError, ValueError) as error:
        _, pull, viewer = _read_pull(gh, repository, number)
        if pull["state"] == "MERGED":
            raise _Merged(pull, viewer) from error
        if re.search(r"HTTP (?:405|409)\b", str(error)):
            raise PublicationRefused(f"GitHub refused the merge: {_clean(str(error))}") from error
        raise


def merge(api, config, captain_id, item_id, *, gh=run_gh):
    """Host side: answer one item's pending merge request."""
    if config.get("workspace_read_only"):
        raise ShiftError("A host merge needs a Captain with a writable workspace")
    root = Path(config["worktrees"])
    root.mkdir(parents=True, exist_ok=True)
    with wait_file_lock(root / f".phalanx-merge-{item_digest(item_id)[:16]}.lock", error=ShiftError):
        request = next((row for row in api(ROUTE)["requests"] if row["item_id"] == item_id), None)
        if request is None:
            return {"item_id": item_id, "outcome": "nothing_pending"}

        def answer(outcome, **fields):
            return api(f"/v1/items/{_q(item_id)}/executions/{_q(request['execution_id'])}/host-merge",
                       body={"captain_id": captain_id, "request_id": request["id"], "outcome": outcome, **fields})

        started = request["status"] == "started"
        if request["authorization"] is None and not started:
            return {"item_id": item_id, "outcome": "needs_owner", "pr_url": request["pr_url"], "head": request["head"],
                    "reason": "The owner has not authorized host-side merging for this PR"}
        result = {"item_id": item_id, "pr_url": request["pr_url"], "head": request["head"]}
        try:
            try:
                repository = github_repository(repository_remotes(api).get(request["repository_id"]) or "")
                mapping = config["repositories"].get(request["repository_id"])
                url = _PULL.fullmatch(request["pr_url"])
                if repository is None or not mapping or not url or url[1].lower() != repository.lower():
                    raise PublicationRefused("The PR is not in a registered GitHub repository mapped on this runner")
                number = int(url[2])
                method = _verify(gh, repository, number, request, item_branch(item_id),
                                 request["target_branch"] or mapping["base_branch"])
                try:
                    # Last step before the merge: the server re-reads authority, stops, holds and review.
                    answer("started")
                except APIError as error:
                    if error.status == 409:
                        raise PublicationRefused(f"Not merged: {error.detail}") from error
                    raise
                started = True
                commit = _merge(gh, repository, number, request["head"], method)
            except _Merged as merged:
                pull = merged.pull
                if (not started or pull["headRefOid"] != request["head"]
                        or (pull["mergedBy"] or {}).get("login") != merged.viewer):
                    raise PublicationRefused("The PR was already merged, but not by this request") from merged
                commit = pull["mergeCommit"]["oid"]
            answer("merged", merge_commit=commit)
            return {**result, "outcome": "merged", "merge_commit": commit}
        except PublicationRefused as error:
            reason = _clean(str(error))
            try:
                answer("refused", reason=reason)
            except APIError as unrecorded:
                # For example, this Captain's shift ended. The request stays open for the next one.
                return {**result, "outcome": "retry",
                        "reason": _clean(f"{reason}. That could not be recorded: {unrecorded}"),
                        "retry_trigger": "an on-shift Captain runs this command, or the service responds again"}
            return {**result, "outcome": "refused", "reason": reason}
        except (ShiftError, APIError, KeyError, TypeError, ValueError) as error:
            # Nothing is known to have failed a gate. The request stays open and replays from GitHub's state.
            return {**result, "outcome": "retry", "reason": _clean(str(error) or type(error).__name__),
                    "retry_trigger": RETRY_TRIGGER if isinstance(error, PublicationBlocked) else
                    "the service responds again; rerun the same command, or wait for the next Captain wake"}


def required_actions(api, config, captain_id):
    """Requests this Captain can answer now: allowed and unblocked, or begun with an unrecorded outcome.

    The server leaves out Captains that the owner's handoff keeps off the item; older servers name none.
    """
    return [{"item_id": row["item_id"], "execution_id": row["execution_id"],
             "action": f"On the host, outside any agent sandbox, run phx shift merge --captain {captain_id} "
                       f"--item {row['item_id']}"}
            for row in api(ROUTE)["requests"]
            if row["repository_id"] in config["repositories"] and captain_id in row.get("captain_ids", (captain_id,))
            and (row["status"] == "started" or (row["authorization"] and not row["blocked"]))]
