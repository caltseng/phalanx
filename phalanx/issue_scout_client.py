"""Advance durable scouting pages within the existing Captain wake."""

import os
from time import monotonic

from .api_client import APIError
from .github import GitHubClient, GitHubError, github_repository
from .issue_snapshot import comment_context


SCOUT_GOAL_LIMIT = 16_000
SCOUT_WAKE_BUDGET_SECONDS = 90
IMPORT_DECISIONS = ("looks_skipped", "unclear")


def read_scout_status(api, *, recovering=False):
    """Read the optional Scout view without exposing API response bodies."""
    try:
        current = api("/v1/issue-scout")
    except APIError:
        current = {"state": "failed", "last_pass": None}
    else:
        if not recovering:
            return current
    resume_trigger = ("Next Captain wake reconciles the durable claim/cursor" if recovering
                      else "Retry the Scout status read when the API is available")
    return {**current, "observation_error": "api", "resume_trigger": f"{resume_trigger}; do not replace the Captain"}


def issue_imports(api, *, needs_decision=False):
    """List imports whose linked item was filed for something else. Changes nothing."""
    imports = [
        {**entry, "import_command": f"phx ingest-issue {entry['repository_id']} {entry['number']}"}
        if entry["assessment"] in IMPORT_DECISIONS else entry
        for entry in api("/v1/issue-scout/imports")["imports"]
    ]
    undecided = [entry for entry in imports if entry["assessment"] in IMPORT_DECISIONS]
    summary = (f"{len(undecided)} earlier issue import(s) need a decision; run an entry's import_command "
               "only if its issue was wrongly skipped" if undecided
               else "No earlier issue imports need a decision")
    return {"summary": summary, "imports": undecided if needs_decision else imports}


def scout(api, captain_id):
    """Return the scout view after advancing a bounded batch of pages."""
    deadline = monotonic() + SCOUT_WAKE_BUDGET_SECONDS
    result = read_scout_status(api)
    if "observation_error" in result or not result["settings"]["enabled"] or result["state"] == "configured":
        return result
    identity = {}
    try:
        result = api("/v1/issue-scout/claim", body={"captain_id": captain_id})
        while result["claim"] is not None:
            result = _scout_page(api, result["claim"], result["settings"], deadline, identity)
            if result["state"] != "running":
                return result
            # Older servers ignore claim_next and return only the page receipt.
            if "claim" not in result:
                if monotonic() >= deadline:
                    return result
                result = api("/v1/issue-scout/claim", body={"captain_id": captain_id})
        return result
    except APIError:
        return read_scout_status(api, recovering=True)


def _scout_page(api, claim, configuration, deadline, identity):
    """Record one page; identity keeps the GitHub user verified earlier in this wake."""
    route = f"/v1/issue-scout/passes/{claim['id']}"
    token = os.environ.get("PHALANX_GITHUB_TOKEN")
    failure = None
    http_status, retry_after = None, 300
    if not token:
        failure = "credential"
    else:
        repository = github_repository(claim["remote"])
        owner, name = repository.split("/")
        client = GitHubClient(owner, name, token=token)
        try:
            if not identity:
                identity.update(client.authenticated_user())
            if (identity["id"] != configuration["author_id"]
                    or identity["login"].casefold() != configuration["author_login"].casefold()):
                failure = "identity"
            else:
                issues, has_more, last_updated_at = client.scout_issues_page(claim["page"], claim.get("since"))
                unavailable = []
                # Approval changes nothing on GitHub, so the listing may omit an approved issue.
                for number in sorted(set(claim.get("approved", ())) - {issue["number"] for issue in issues}):
                    issue = client.scout_issue(number)
                    if issue is None:
                        unavailable.append(number)
                    else:
                        issues.append(issue)
                numbers = [issue["number"] for issue in issues if issue["state"] == "open"]
                candidates = api(route + "/candidates", body={
                    "claim_id": claim["claim_id"], "repository_id": claim["repository_id"],
                    "numbers": numbers})["numbers"] if numbers else ()
                for issue in issues:
                    body = issue["body"]
                    if issue["number"] in candidates:
                        body += comment_context(client.issue_comments(issue["number"]),
                                                repository, configuration, owner_only=True)
                    if len(body.rstrip()) > SCOUT_GOAL_LIMIT:
                        # Keep it over the per-issue intake limit without rejecting the entire page.
                        body = body[:SCOUT_GOAL_LIMIT] + "\n\n[Over the issue intake limit; scope before importing.]"
                    issue["body"] = body
        except GitHubError as error:
            failure = "github"
            http_status = error.status
            retry_after = min(604800, error.retry_after_seconds or 300)
    if failure:
        return api(route + "/failure", body={
            "claim_id": claim["claim_id"], "kind": failure,
            "http_status": http_status, "retry_after_seconds": retry_after})
    # An uncertain POST is not a failed/empty scan. Its claim/cursor survive until the
    # next wake; atomic server intake and per-page receipts reconcile a lost response.
    # As with a standalone claim, finish a page requested before the deadline
    # even if the lease arrives after it. Never leave a known lease idle.
    page = "/page?claim_next=true" if monotonic() < deadline else "/page"
    return api(route + page, body={
        "claim_id": claim["claim_id"], "repository_id": claim["repository_id"], "page": claim["page"],
        "verified_login": identity["login"], "verified_id": identity["id"],
        "issues": issues, "has_more": has_more, "last_updated_at": last_updated_at, "unavailable": unavailable})
