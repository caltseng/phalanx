"""GitHub repository identities and deployment observation window."""

from datetime import timedelta
from hashlib import sha256
import re


DEPLOYMENT_WINDOW = timedelta(hours=24)


GITHUB_REMOTE = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([a-z0-9_.-]+/[a-z0-9_.-]+?)(?:\.git)?/?", re.IGNORECASE | re.ASCII,
)


def github_repository(remote, *, lowercase=True):
    match = GITHUB_REMOTE.fullmatch(remote)
    return (match[1].lower() if lowercase else match[1]) if match else None


def github_issue_key(repository_id, repository, number):
    identity = f"{repository_id}:{repository}:{number}"
    return f"github-issue:{sha256(identity.encode()).hexdigest()}"
