"""GitHub HTTP primitives for intake and independent reconciliation."""

import http.client
import json
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from time import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, build_opener

from .api_client import NoRedirect, quote_segment
from .cli_errors import GitHubError
from .tool_path import find_tool, tool_environment

_SHA = re.compile(r"[0-9a-fA-F]{40}")
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel="next"')
GITHUB_TIMEOUT_SECONDS = 30
SCOUT_PAGE_SIZE = 100  # GitHub's maximum
# Reconciler observation window for post-merge deployments.
DEPLOYMENT_WINDOW = timedelta(hours=24)
GITHUB_REMOTE = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([a-z0-9_.-]+/[a-z0-9_.-]+?)(?:\.git)?/?", re.IGNORECASE | re.ASCII,
)


def github_repository(remote, *, lowercase=True):
    match = GITHUB_REMOTE.fullmatch(remote)
    return (match[1].lower() if lowercase else match[1]) if match else None


def gh_cli_token():
    """Return the token gh holds for github.com; raise OSError or SubprocessError when there is none to read."""
    executable = find_tool("gh")
    if executable is None:
        raise FileNotFoundError("gh was not found on PATH")
    return subprocess.run([executable, "auth", "token", "--hostname", "github.com"], env=tool_environment(),
                          capture_output=True, text=True, timeout=10, check=True).stdout.strip()


def github_issue_key(repository_id, repository, number):
    identity = f"{repository_id}:{repository}:{number}"
    return f"github-issue:{sha256(identity.encode()).hexdigest()}"


@dataclass(frozen=True)
class HTTPResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


def _read_retry_delay(response: HTTPResponse) -> int | None:
    headers = {name.lower(): value for name, value in response.headers.items()}
    limited = response.status == 429 or (response.status == 403 and (
        headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers
        or b"secondary rate limit" in response.body.lower()
    ))
    if not limited and response.status != 408 and not 500 <= response.status <= 599:
        return None
    delay = 0
    if limited:
        reset = headers.get("x-ratelimit-reset", "")
        if headers.get("x-ratelimit-remaining") == "0" and re.fullmatch(r"[0-9]{1,12}", reset):
            delay = max(0, int(reset) - int(time()))
    retry = headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]{1,10}", retry):
        return max(delay, int(retry))
    return delay or (60 if limited else 0)


Transport = Callable[[Request, float], HTTPResponse]


def _send(request: Request, timeout: float, *, max_bytes: int | None = None) -> HTTPResponse:
    try:
        response = build_opener(NoRedirect()).open(request, timeout=timeout)
    except HTTPError as error:
        response = error
    with response:
        body = response.read() if max_bytes is None else response.read(max_bytes + 1)
        return HTTPResponse(response.code, dict(response.headers.items()), body)


@dataclass(frozen=True)
class Issue:
    number: int
    url: str
    title: str
    body: str


@dataclass(frozen=True)
class IssueComment:
    url: str
    author: str
    body: str
    created_at: str
    updated_at: str
    author_id: int | None


@dataclass(frozen=True)
class CommitChecks:
    sha: str
    check_runs: tuple[dict[str, Any], ...]
    statuses: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class PullRequest:
    number: int
    node_id: str
    url: str
    state: str
    draft: bool
    merged: bool | None
    head_sha: str
    head_ref: str
    head_owner: str | None
    head_repository: str | None
    base_sha: str
    base_ref: str
    base_repository: str
    merge_commit_sha: str | None
    mergeable: bool | None
    merged_at: str | None = None
    additions: int | None = None
    deletions: int | None = None


def _pull_request(data: dict, *, exact: bool = False) -> PullRequest:
    head, base = data["head"], data["base"]
    head_repo = head.get("repo")
    result = PullRequest(
        number=data["number"],
        node_id=data["node_id"],
        url=data["html_url"],
        state=data["state"],
        draft=data["draft"],
        merged=data["merged"] if exact else data.get("merged"),
        head_sha=head["sha"],
        head_ref=head["ref"],
        head_owner=head["user"]["login"] if head.get("user") else None,
        head_repository=head_repo["full_name"] if head_repo is not None else None,
        base_sha=base["sha"],
        base_ref=base["ref"],
        base_repository=base["repo"]["full_name"],
        merge_commit_sha=data["merge_commit_sha"],
        mergeable=data["mergeable"] if exact else data.get("mergeable"),
        merged_at=data.get("merged_at"),
        additions=data.get("additions"),
        deletions=data.get("deletions"),
    )
    if (
        type(result.number) is not int or result.number < 1
        or not all(
            isinstance(value, str) and value
            for value in (result.node_id, result.url, result.head_ref,
                          result.base_ref, result.base_repository)
        )
        or result.state not in ("open", "closed")
        or type(result.draft) is not bool
        or (exact and type(result.merged) is not bool)
        or (result.mergeable is not None and type(result.mergeable) is not bool)
        or (result.head_owner is not None and not isinstance(result.head_owner, str))
        or (
            head_repo is not None
            and (
                not isinstance(result.head_repository, str)
                or not re.fullmatch(r"[^/]+/[^/]+", result.head_repository)
            )
        )
        or not _SHA.fullmatch(result.head_sha)
        or not _SHA.fullmatch(result.base_sha)
        or (result.merge_commit_sha is not None and not _SHA.fullmatch(result.merge_commit_sha))
        or (result.merged_at is not None and not isinstance(result.merged_at, str))
    ):
        raise ValueError("invalid pull request fields")
    return result


def _author(node: dict) -> str:
    author = node.get("author")
    return f"@{author['login']}" if author else "A deleted user"


class GitHubClient:
    def __init__(
        self,
        owner: str,
        repo: str,
        *,
        token: str,
        transport: Transport = _send,
    ):
        if not token.strip() or "\r" in token or "\n" in token:
            raise ValueError("a local GitHub token is required")
        for segment in (owner, repo):
            if segment in ("", ".", "..") or "/" in segment or "\\" in segment:
                raise ValueError("owner and repo must be separate path segments")
        self._repository = f"{owner}/{repo}"
        self._repo_url = f"https://api.github.com/repos/{quote_segment(owner)}/{quote_segment(repo)}"
        self._headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "Phalanx",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self._transport = transport

    @property
    def repository(self) -> str:
        return self._repository

    def get_delete_branch_on_merge(self) -> bool:
        operation = "read automatic head-branch deletion"
        data, _ = self._request(operation, "GET", self._repo_url)
        enabled = data.get("delete_branch_on_merge") if isinstance(data, dict) else None
        if not isinstance(enabled, bool):
            raise GitHubError(operation, "missing or invalid delete_branch_on_merge setting")
        return enabled

    def _request(self, operation, method, url, *, payload=None, expected=200):
        headers = self._headers.copy()
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        request = Request(url, data=body, headers=headers, method=method)
        try:
            response = self._transport(request, GITHUB_TIMEOUT_SECONDS)
        except (OSError, http.client.HTTPException) as error:
            raise GitHubError(
                operation, f"transport failure ({type(error).__name__})",
                retry_after_seconds=0 if method == "GET" else None,
            ) from None
        if response.status != expected:
            raise GitHubError(
                operation, f"GitHub returned HTTP {response.status}", response.status,
                retry_after_seconds=_read_retry_delay(response),
            )
        try:
            return json.loads(response.body), response.headers
        except (ValueError, UnicodeError):
            raise GitHubError(operation, "invalid JSON response", response.status) from None

    def _pages(
        self, operation: str, url: str, key: str | None = None, *,
        page_limit: int | None = None,
    ) -> Iterator[dict]:
        origin = urlsplit(url)
        visited = set()
        while url:
            if url in visited:
                raise GitHubError(operation, "pagination loop")
            if page_limit is not None and len(visited) >= page_limit:
                raise GitHubError(operation, "pagination limit reached")
            visited.add(url)
            data, headers = self._request(operation, "GET", url)
            records = data if key is None else (data.get(key) if isinstance(data, dict) else None)
            if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
                raise GitHubError(operation, "invalid page response")
            yield from records
            link = next((value for name, value in headers.items() if name.lower() == "link"), "")
            match = _NEXT_LINK.search(link)
            if not match:
                return
            url = urljoin(url, match[1])
            target = urlsplit(url)
            if (target.scheme, target.netloc) != (origin.scheme, origin.netloc) or target.fragment:
                raise GitHubError(operation, "untrusted pagination URL")

    def _issue_response(self, number, operation, method="GET", *, payload=None):
        if type(number) is not int or number < 1:
            raise ValueError("a positive issue number is required")
        data, _ = self._request(operation, method, f"{self._repo_url}/issues/{number}", payload=payload)
        if (not isinstance(data, dict) or "pull_request" in data
                or type(data.get("number")) is not int or data["number"] != number
                or not isinstance(data.get("html_url"), str)
                or data["html_url"].casefold() != self._issue_web_url(number).casefold()):
            raise GitHubError(operation, "invalid issue response (expected the source issue, not a PR)")
        return data

    def get_issue(self, number: int) -> Issue:
        operation = "get issue"
        data = self._issue_response(number, operation)
        try:
            issue = Issue(data["number"], data["html_url"], data["title"], data["body"] or "")
            if (
                not isinstance(issue.title, str) or not issue.title.strip()
                or data["body"] is not None and not isinstance(data["body"], str)
            ):
                raise ValueError("unexpected issue fields")
        except (KeyError, TypeError, ValueError):
            raise GitHubError(operation, "invalid issue response (expected an issue, not a PR)") from None
        return issue

    def issue_state(self, number: int) -> tuple[str, datetime]:
        operation = "read source issue state"
        data = self._issue_response(number, operation)
        try:
            updated_at = datetime.fromisoformat(data["updated_at"])
            if data["state"] in ("open", "closed") and updated_at.utcoffset() is not None:
                return data["state"], updated_at
        except (KeyError, TypeError, ValueError):
            pass
        raise GitHubError(operation, "invalid issue state")

    def issue_reopened_since(self, number: int, merged_at: datetime) -> bool:
        operation = "read source issue events"
        for event in self._pages(operation, f"{self._repo_url}/issues/{number}/events?per_page=100", page_limit=10):
            if not isinstance(event.get("event"), str):
                raise GitHubError(operation, "invalid issue event")
            if event["event"] != "reopened":
                continue
            try:
                reopened_at = datetime.fromisoformat(event["created_at"])
                if reopened_at >= merged_at:
                    return True
            except (KeyError, TypeError, ValueError):
                raise GitHubError(operation, "invalid issue reopen timestamp") from None
        return False

    def add_issue_comment(self, number: int, body: str) -> None:
        operation = "comment on source issue"
        data, _ = self._request(operation, "POST", f"{self._repo_url}/issues/{number}/comments",
                                payload={"body": body}, expected=201)
        if not isinstance(data, dict) or data.get("body") != body:
            raise GitHubError(operation, "comment was not confirmed")

    def close_issue(self, number: int) -> None:
        operation = "close source issue"
        data = self._issue_response(number, operation, "PATCH", payload={"state": "closed", "state_reason": "completed"})
        if data.get("state") != "closed":
            raise GitHubError(operation, "issue closure was not confirmed")

    def authenticated_user(self) -> dict:
        operation = "verify scouting identity"
        data, _ = self._request(operation, "GET", "https://api.github.com/user")
        if (not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] < 1
                or not isinstance(data.get("login"), str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", data["login"])):
            raise GitHubError(operation, "invalid authenticated user response")
        return {"id": data["id"], "login": data["login"]}

    def scout_issues_page(self, page: int, since: str | None = None) -> tuple[list[dict], bool, str | None]:
        """List issues, closures included, updated at or after since, oldest update first.

        Returns the issues, whether the page was full and its last row's update time. That
        time counts pull requests, which are otherwise dropped; callers durably own the cursor.
        """
        if type(page) is not int or page < 1:
            raise ValueError("a positive scout page is required")
        operation = "list scouting issues"
        query = {"state": "all", "sort": "updated", "direction": "asc", "per_page": SCOUT_PAGE_SIZE, "page": page}
        if since is not None:
            query["since"] = datetime.fromisoformat(since).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        data, _ = self._request(operation, "GET", f"{self._repo_url}/issues?{urlencode(query)}")
        if not isinstance(data, list) or len(data) > SCOUT_PAGE_SIZE:
            raise GitHubError(operation, "invalid issue page")
        issues = []
        last_updated_at = None
        for row in data:
            if not isinstance(row, dict):
                raise GitHubError(operation, "invalid issue page entry")
            try:
                last_updated_at = row["updated_at"]
                if datetime.fromisoformat(last_updated_at).utcoffset() is None:
                    raise ValueError("unexpected update time")
            except (KeyError, TypeError, ValueError):
                raise GitHubError(operation, "invalid issue page entry") from None
            if "pull_request" not in row:
                issues.append(self._scout_issue(row, operation))
        return issues, len(data) == SCOUT_PAGE_SIZE, last_updated_at

    def scout_issue(self, number: int) -> dict | None:
        """Read one issue in scouting form; None when it was deleted, moved or converted to a pull request."""
        operation = "get scouting issue"
        try:
            data, _ = self._request(operation, "GET", f"{self._repo_url}/issues/{number}")
        except GitHubError as error:
            if error.status in (301, 404, 410):
                return None
            raise
        if not isinstance(data, dict) or data.get("number") != number:
            raise GitHubError(operation, "invalid scouting issue response")
        return None if "pull_request" in data else self._scout_issue(data, operation)

    def _scout_issue(self, row: dict, operation: str) -> dict:
        try:
            user = row["user"]
            login, author_id = (user["login"], user["id"]) if user else (None, None)
            if (
                type(row["number"]) is not int or row["number"] < 1
                or row["html_url"].casefold() != self._issue_web_url(row["number"]).casefold()
                or row["state"] not in ("open", "closed")
                or not isinstance(row["title"], str) or not row["title"].strip()
                or row["body"] is not None and not isinstance(row["body"], str)
                or len(row["body"] or "") > 1000000
                or login is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,92}(?:\[bot\])?", login)
                or author_id is not None and (type(author_id) is not int or author_id < 1)
                or datetime.fromisoformat(row["updated_at"]).utcoffset() is None
            ):
                raise ValueError("unexpected issue fields")
        except (KeyError, TypeError, ValueError, AttributeError):
            raise GitHubError(operation, "invalid scouting issue response") from None
        return {
            "number": row["number"], "author_login": login, "author_id": author_id,
            "state": row["state"], "title": row["title"], "body": row["body"] or "",
            "updated_at": row["updated_at"]}

    def _issue_web_url(self, number: int) -> str:
        return f"https://github.com/{self._repository}/issues/{number}"

    def issue_comments(self, number: int, *, since: datetime | None = None, page_limit=None) -> Iterator[IssueComment]:
        if type(number) is not int or number < 1:
            raise ValueError("a positive issue number is required")
        operation = "list issue comments"
        query = {"per_page": 100}
        if since is not None:
            query["since"] = since.isoformat()
        for data in self._pages(operation, f"{self._repo_url}/issues/{number}/comments?{urlencode(query)}", page_limit=page_limit):
            try:
                user = data["user"]
                author = user["login"] if user is not None else "deleted user"
                comment = IssueComment(data["html_url"], author, data["body"],
                                       data["created_at"], data["updated_at"], user["id"] if user else None)
                if (
                    type(data["id"]) is not int or data["id"] < 1
                    or not isinstance(comment.url, str)
                    or comment.url.casefold()
                    != f"{self._issue_web_url(number)}#issuecomment-{data['id']}".casefold()
                    or not isinstance(author, str) or not author.strip()
                    or not isinstance(comment.body, str)
                    or user is not None and (type(comment.author_id) is not int or comment.author_id < 1)
                    or datetime.fromisoformat(comment.created_at).utcoffset() is None
                    or datetime.fromisoformat(comment.updated_at).utcoffset() is None
                ):
                    raise ValueError("invalid comment fields")
            except (KeyError, TypeError, ValueError):
                raise GitHubError(operation, "invalid issue comment response") from None
            yield comment

    def get_pull_request(self, number: int) -> PullRequest:
        operation = "get pull request"
        data, _ = self._request(operation, "GET", self._pull_url(number))
        try:
            pull = _pull_request(data, exact=True)
            if pull.number != number or pull.base_repository.casefold() != self._repository.casefold():
                raise ValueError("unexpected pull request identity")
        except (AttributeError, KeyError, TypeError, ValueError):
            raise GitHubError(operation, "invalid pull request response") from None
        return pull

    def _pull_url(self, number: int) -> str:
        if type(number) is not int or number < 1:
            raise ValueError("a positive PR number is required")
        return f"{self._repo_url}/pulls/{number}"

    def list_matching_pull_requests(
        self, *, head_owner: str, head: str, base: str | None = None,
        page_limit: int | None = None,
    ) -> tuple[PullRequest, ...]:
        """Include closed PRs. Omit base to find PRs retargeted within the repo."""
        operation = "list matching pull requests"
        filters = {"state": "all", "head": f"{head_owner}:{head}", "per_page": "100"}
        if base is not None:
            filters["base"] = base
        query = urlencode(filters)
        matches = []
        for data in self._pages(
            operation, f"{self._repo_url}/pulls?{query}",
            page_limit=page_limit,
        ):
            try:
                pull = _pull_request(data)
            except (AttributeError, KeyError, TypeError, ValueError):
                raise GitHubError(operation, "invalid pull request response") from None
            # GitHub applies the owner-qualified filter even when a deleted
            # fork no longer has an owner in the returned head object.
            if (
                pull.head_ref == head and (base is None or pull.base_ref == base)
                and pull.base_repository.casefold() == self._repository.casefold()
                and (pull.head_owner is None or pull.head_owner.casefold() == head_owner.casefold())
            ):
                matches.append(pull)
        return tuple(matches)


    def get_actionable_feedback(self, number: int, *, page_limit: int = 10) -> tuple[tuple[str, str], ...]:
        """Return (node ID, text) for requested changes and unresolved current review threads.

        Review threads are paged so newer threads are seen even when older ones stay resolved.
        Past the page limit the feedback read so far is returned rather than stalling the item.
        """
        operation = "read pull request feedback"
        query = """
            query ($owner: String!, $name: String!, $number: Int!, $after: String) {
              repository(owner: $owner, name: $name) {
                pullRequest(number: $number) {
                  latestOpinionatedReviews(first: 100) {
                    nodes { id state body author { login } }
                  }
                  reviewThreads(first: 100, after: $after) {
                    pageInfo { hasNextPage endCursor }
                    nodes {
                      id isResolved isOutdated path
                      comments(first: 1) { nodes { body author { login } } }
                    }
                  }
                }
              }
            }
        """
        owner, name = self._repository.split("/")
        feedback, after = [], None
        for page in range(page_limit):
            data, _ = self._request(operation, "POST", "https://api.github.com/graphql", payload={
                "query": query, "variables": {"owner": owner, "name": name, "number": number, "after": after}})
            try:
                if data.get("errors"):
                    raise ValueError("query errors")
                pull = data["data"]["repository"]["pullRequest"]
                threads = pull["reviewThreads"]
                if page == 0:
                    feedback += [
                        (review["id"], f"{_author(review)} requested changes: {review['body'] or 'no summary'}")
                        for review in pull["latestOpinionatedReviews"]["nodes"]
                        if review["state"] == "CHANGES_REQUESTED"
                    ]
                for thread in threads["nodes"]:
                    if thread["isResolved"] or thread["isOutdated"] or not thread["comments"]["nodes"]:
                        continue
                    comment = thread["comments"]["nodes"][0]
                    feedback.append((thread["id"], f"{_author(comment)} on {thread['path']}: {comment['body']}"))
                if any(not isinstance(node, str) or not node or not isinstance(text, str)
                       for node, text in feedback):
                    raise ValueError("invalid feedback")
                after = threads["pageInfo"]["endCursor"] if threads["pageInfo"]["hasNextPage"] else None
                if after is not None and not isinstance(after, str):
                    raise ValueError("invalid cursor")
            except (AttributeError, KeyError, TypeError, ValueError) as error:
                raise GitHubError(operation, f"invalid feedback response ({error})") from None
            if after is None:
                break
        return tuple(feedback)

    def get_commit_checks(
        self, sha: str, *, page_limit: int = 10,
        include_runs: bool = True, include_statuses: bool = True,
        all_runs: bool = False,
    ) -> CommitChecks:
        """Read provider evidence for one immutable revision, including legacy statuses."""
        if not _SHA.fullmatch(sha):
            raise ValueError("a full commit SHA is required")
        commit = f"{self._repo_url}/commits/{sha}"
        run_filter = "&filter=all" if all_runs else ""
        runs = tuple(self._pages(
            "list check runs", f"{commit}/check-runs?per_page=100{run_filter}", "check_runs",
            page_limit=page_limit,
        )) if include_runs else ()
        statuses = tuple(self._pages(
            "list commit statuses", f"{commit}/statuses?per_page=100",
            page_limit=page_limit,
        )) if include_statuses else ()
        return CommitChecks(sha, runs, statuses)

    def get_branch_tip(self, branch: str) -> str:
        operation = "get target branch tip"
        ref = f"refs/heads/{branch}"
        data, _ = self._request(
            operation, "GET", f"{self._repo_url}/git/ref/{quote_segment(ref[5:], safe='/')}",
        )
        try:
            sha = data["object"]["sha"]
            if data["ref"] == ref and data["object"]["type"] == "commit" and _SHA.fullmatch(sha):
                return sha
        except (KeyError, TypeError):
            pass
        raise GitHubError(operation, "invalid target branch response")

    def get_recent_first_parents(self, branch: str) -> tuple[str, ...]:
        """The branch's own commits, newest first, as far as the 100 most recent commits reach."""
        operation = "list target branch commits"
        sha = self.get_branch_tip(branch)
        data, _ = self._request(operation, "GET", f"{self._repo_url}/commits?sha={sha}&per_page=100")
        try:
            parents = {row["sha"]: [parent["sha"] for parent in row["parents"]] for row in data}
        except (KeyError, TypeError):
            raise GitHubError(operation, "invalid commit list response") from None
        if sha not in parents:
            raise GitHubError(operation, "commit list omits the branch tip")
        history = []
        while sha in parents:
            history.append(sha)
            # Popping also ends a malformed cyclic history.
            sha = next(iter(parents.pop(sha)), None)
        return tuple(history)

    def _commit_object(self, sha: str, operation: str) -> dict:
        if not _SHA.fullmatch(sha):
            raise ValueError("a full commit SHA is required")
        data, _ = self._request(operation, "GET", f"{self._repo_url}/git/commits/{sha}")
        if not isinstance(data, dict) or data.get("sha") != sha:
            raise GitHubError(operation, "invalid Git commit identity")
        return data

    def get_commit_parents(self, sha: str) -> tuple[str, ...]:
        operation = "get test merge commit"
        data = self._commit_object(sha, operation)
        try:
            parents = tuple(parent["sha"] for parent in data["parents"])
            if all(_SHA.fullmatch(parent) for parent in parents):
                return parents
        except (KeyError, TypeError):
            pass
        raise GitHubError(operation, "invalid test merge commit response")

    def get_commit_message(self, sha: str) -> str:
        operation = "get merged PR head commit message"
        data = self._commit_object(sha, operation)
        message = data.get("message")
        if not isinstance(message, str):
            raise GitHubError(operation, "invalid Git commit message")
        return message

    def is_on_branch(self, sha: str, branch: str) -> bool:
        """Whether the commit is reachable from the branch tip."""
        if not _SHA.fullmatch(sha):
            raise ValueError("a full commit SHA is required")
        operation = "compare commit with branch"
        data, _ = self._request(
            operation, "GET", f"{self._repo_url}/compare/{sha}...{quote_segment(branch, safe='/')}",
        )
        status = data.get("status") if isinstance(data, dict) else None
        if status in ("identical", "ahead", "behind", "diverged"):
            return status in ("identical", "ahead")
        raise GitHubError(operation, "invalid comparison response")

    def quarantine_runs(self, since):
        params = urlencode({"branch": "main", "created": f">={since}", "per_page": 100})
        return list(self._pages("list quarantine soak runs",
                                f"{self._repo_url}/actions/workflows/quarantine-soak.yml/runs?{params}",
                                "workflow_runs", page_limit=10))

    def quarantine_artifacts(self, run_id):
        return self._pages("list quarantine soak artifacts",
                           f"{self._repo_url}/actions/runs/{run_id}/artifacts?per_page=100",
                           "artifacts", page_limit=4)

    def quarantine_archive(self, artifact_id):
        operation = "download quarantine soak artifact"
        limit = 1024 * 1024
        try:
            response = self._transport(Request(
                f"{self._repo_url}/actions/artifacts/{artifact_id}/zip", headers=self._headers),
                GITHUB_TIMEOUT_SECONDS)
            if response.status != 302:
                raise GitHubError(operation, f"GitHub returned HTTP {response.status}", response.status,
                                  retry_after_seconds=_read_retry_delay(response))
            location = next((v for k, v in response.headers.items() if k.lower() == "location"), "")
            target = urlsplit(location)
            if (target.scheme != "https" or target.username is not None or target.port is not None
                    or not (target.hostname or "").endswith((".blob.core.windows.net", ".actions.githubusercontent.com"))
                    or target.fragment):
                raise GitHubError(operation, "untrusted artifact storage URL")
            response = _send(Request(location), GITHUB_TIMEOUT_SECONDS, max_bytes=limit)
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise GitHubError(operation, f"download failed ({type(error).__name__})") from None
        if response.status != 200 or len(response.body) > limit:
            raise GitHubError(operation, "invalid or oversized archive", response.status)
        return response.body


def merge_method(github, merge_commit: str, head: str, base_ref: str) -> str | None:
    """How GitHub merged a PR whose final head is ``head``.

    "merge" when the merge commit's second parent is the head, "squash_or_rebase" when it is a
    single-parent commit on the base branch, else None. GitHub doesn't say which method it used.
    """
    parents = github.get_commit_parents(merge_commit)
    if len(parents) == 2 and parents[1] == head:
        return "merge"
    if len(parents) == 1 and github.is_on_branch(merge_commit, base_ref):
        return "squash_or_rebase"
    return None
