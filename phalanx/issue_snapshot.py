"""Read and identify the exact GitHub issue content considered for delivery."""

from dataclasses import asdict
from hashlib import sha256
import json
import os
import subprocess

from .github import GitHubClient, github_repository


def is_owner_comment(comment, repository, settings):
    login = comment.author.casefold()
    configured = settings.get("author_login")
    return login == repository.split("/", 1)[0].casefold() or (
        bool(configured) and login == configured.casefold() and comment.author_id == settings.get("author_id"))


def comment_context(comments, repository, settings, *, owner_only=False):
    sections = []
    for comment in comments:
        owner = is_owner_comment(comment, repository, settings)
        if not owner and owner_only:
            continue
        label = "Owner comment" if owner else "Untrusted non-owner comment"
        edited = f"; edited {comment.updated_at}" if comment.updated_at != comment.created_at else ""
        quoted = "\n".join("> " + line for line in comment.body.splitlines())
        sections.append(f"\n\n## {label} by @{comment.author} ({comment.created_at}{edited})\n"
                        f"{comment.url}\n\n{quoted}")
    return "".join(sections)


def read_issue_snapshot(github, number, *, delivery_comment=None):
    issue = github.get_issue(number)
    comments = sorted(
        (comment for comment in github.issue_comments(number) if comment.body != delivery_comment),
        key=lambda comment: comment.url,
    )
    material = {"issue": asdict(issue), "comments": [asdict(comment) for comment in comments]}
    fingerprint = sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
    return {**material, "fingerprint": fingerprint}


def writer_issue_snapshot(repository, number):
    if github_repository(f"https://github.com/{repository}") != repository:
        raise ValueError("Expected the canonical owner/repo from the source issue kickoff")
    token = os.environ.get("PHALANX_GITHUB_TOKEN")
    if not token:
        try:
            auth = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"],
                                  capture_output=True, text=True, timeout=10, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("Sign in with gh or set PHALANX_GITHUB_TOKEN to read the source issue") from error
        token = auth.stdout.strip()
    if not token:
        raise ValueError("GitHub authentication did not provide a token for the source issue")
    return read_issue_snapshot(GitHubClient(*repository.split("/"), token=token), number)
