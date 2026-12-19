"""Explicit local GitHub issue snapshots submitted through owner API intake."""

import os

from .api_client import repository_remotes
from .github import GitHubClient, github_issue_key, github_repository
from .issue_snapshot import comment_context


def ingest_issue(api, repository_id, number, target, *, key=None, publication_mode="ready"):
    if not os.environ.get("PHALANX_OWNER_TOKEN"):
        raise ValueError("PHALANX_OWNER_TOKEN is required for this command")
    token = os.environ.get("PHALANX_GITHUB_TOKEN", "")
    if not token:
        raise ValueError("Set PHALANX_GITHUB_TOKEN in the local environment to read GitHub issues")
    registered = repository_remotes(api).get(repository_id)
    if registered is None:
        raise ValueError("Repository not registered; register its expected remote before importing")
    repository = github_repository(registered)
    if repository is None:
        raise ValueError("Issue ingestion requires a registered github.com repository remote")
    owner, name = repository.split("/")
    github = GitHubClient(owner, name, token=token)
    issue = github.get_issue(number)
    goal = f"{issue.title}\n\nGitHub issue: {issue.url}\n\n{issue.body}".rstrip()
    settings = api("/v1/issue-scout")["settings"]
    goal += comment_context(github.issue_comments(number), repository, settings)
    # The server owns intake limits: an oversized issue is rejected with HTTP 422 and creates no item.
    payload = {"repository_id": repository_id, "goal": goal, "target": target,
               "context_links": [issue.url], "publication_mode": publication_mode,
               "source_issue": {"repository": repository, "number": issue.number}}
    # Keep issue edits from silently creating another item after an uncertain POST.
    key = key or github_issue_key(repository_id, repository, number)
    return api("/v1/items", key=key, body=payload)
