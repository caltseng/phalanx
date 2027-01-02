"""Authenticated Phalanx HTTP primitives shared by direct clients."""

from http.client import HTTPException, RemoteDisconnected
from itertools import count
import json
import logging
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .preview_budget import deadline as preview_deadline, remaining as remaining_preview_time


def _read_body(response):
    if preview_deadline.get() is None:
        return response.read()
    body = bytearray()
    while True:
        remaining_preview_time(0)
        chunk = response.read1(65536)
        if not chunk:
            return body
        body.extend(chunk)

class APIError(ValueError):
    """An API failure; `status` is the HTTP status, or None when no response arrived."""

    def __init__(self, message, status=None, detail=None):
        super().__init__(message)
        self.status = status
        self.detail = detail


class ExecutionPaginationError(APIError):
    """The execution listing could not be read completely."""


class RepeatedExecutionCursor(ExecutionPaginationError):
    """The execution listing stopped because the server repeated a cursor."""


def repository_remotes(api):
    return {entry["id"]: entry["remote"] for entry in api("/v1/repositories")}


def resolve_repository(api, reference):
    """Return (repository ID, remote) for a registered ID or GitHub owner/name.

    Mirrors the server's intake resolution: IDs cannot contain "/", so an exact ID wins;
    a GitHub name matches case-insensitively and must identify exactly one registration.
    """
    from .github import github_repository

    remotes = repository_remotes(api)
    if "/" not in reference:
        if reference not in remotes:
            raise ValueError(f"Repository not registered: {reference}")
        return reference, remotes[reference]
    matches = sorted(repository_id for repository_id, remote in remotes.items()
                     if (github_repository(remote) or "") == reference.lower())
    if not matches:
        raise ValueError(f"Repository not registered: no registered repository has GitHub name {reference}")
    if len(matches) > 1:
        raise ValueError(f"GitHub name {reference} matches several registered repositories "
                         f"({', '.join(matches)}); pass one repository ID")
    return matches[0], remotes[matches[0]]


def iter_executions(api, kind, *, endpoint="/v1/operator/executions", page_limit=100, **filters):
    query = {"kind": kind, "limit": 100, **filters}
    seen = set()
    for page_number in count():
        if page_limit is not None and page_number >= page_limit:
            raise ExecutionPaginationError(f"observation exceeded the {page_limit}-page reconciliation bound")
        page = api(endpoint + "?" + urlencode(query))
        if (not isinstance(page, dict) or not isinstance(page.get("items"), list)
                or "next_cursor" not in page or not isinstance(page["next_cursor"], (str, type(None)))):
            raise ExecutionPaginationError("observation is incomplete; retry full reconciliation")
        yield from page["items"]
        cursor = page["next_cursor"]
        if not cursor:
            return
        if cursor in seen:
            raise RepeatedExecutionCursor("pagination cursor repeated")
        seen.add(cursor)
        query["cursor"] = cursor


def quote_segment(value, safe=""):
    """Encode one complete path segment, including embedded slashes unless `safe` keeps them."""
    return quote(value, safe=safe)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_api_url(base_url):
    url = urlsplit(base_url)
    if (
        not url.hostname or url.username or url.password or url.query or url.fragment
        or (url.scheme != "https" and not (
            url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        ))
    ):
        raise ValueError("Use HTTPS or a loopback HTTP API URL without credentials")


def _store_busy_retry(exc, detail):
    if exc.code != 503 or exc.headers.get("Retry-After") != "1":
        return False
    try:
        response = json.loads(detail)
    except json.JSONDecodeError:
        return False
    message = response.get("detail") if isinstance(response, dict) else None
    return isinstance(message, str) and message.endswith("; retry the same request")


def _connection_reset(exc):
    reason = exc.reason if isinstance(exc, URLError) else exc
    # urllib's empty-response error also inherits ConnectionResetError.
    return isinstance(reason, ConnectionResetError) and not isinstance(reason, RemoteDisconnected)


class APIClient:
    def __init__(self, base_url, token, *, timeout=30, captain_id=None, captain_session=None):
        try:
            validate_api_url(base_url)
        except ValueError as exc:
            raise APIError(str(exc)) from None
        if not token:
            raise APIError("Set PHALANX_OWNER_TOKEN or PHALANX_RUNNER_TOKEN, "
                           "or register this worktree's writer credential")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())
        self.captain_id = captain_id
        self.captain_session = captain_session

    def call(self, route, body=None, *, method=None, key=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        if self.captain_id:
            headers["X-Phalanx-Captain-ID"] = self.captain_id
        elif self.captain_session:
            headers["X-Phalanx-Captain-Session"] = self.captain_session
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        data = None if body is None else json.dumps(body).encode("utf-8")
        for attempt in range(2):
            call = Request(self.base_url + route, headers=headers, method=method, data=data)
            try:
                with self.opener.open(call, timeout=remaining_preview_time(self.timeout)) as response:
                    if ((self.captain_id or self.captain_session)
                            and response.headers.get("X-Phalanx-Liveness") == "unconfirmed"):
                        logging.getLogger(__name__).warning(
                            "Captain liveness refresh was not confirmed; the API operation succeeded.")
                    result = json.loads(_read_body(response))
                    remaining_preview_time(self.timeout)
                    return result
            except HTTPError as exc:
                with exc:
                    detail = _read_body(exc).decode("utf-8", errors="replace")
                if attempt == 0 and _store_busy_retry(exc, detail):
                    time.sleep(1)
                    continue
                raise APIError(f"Phalanx API returned HTTP {exc.code}: {detail} (for {route})",
                               exc.code, detail) from exc
            except (OSError, HTTPException, ValueError) as exc:
                remaining_preview_time(self.timeout)
                if (attempt == 0 and (key or call.get_method() in {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
                        and _connection_reset(exc)):
                    time.sleep(remaining_preview_time(0.25))
                    continue
                raise APIError(
                    f"Phalanx API unavailable for {route}: {exc}. "
                    "Any mutation's acceptance is unknown; reconcile status before retrying. "
                    "This is not a stop or an authorization response."
                ) from exc
