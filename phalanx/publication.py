"""Publish a sandboxed writer's reviewed head with the host's own Git and gh access.

A sandboxed writer records a request in its worktree's Git directory. The host treats that file, and
every other file the sandbox can write, as untrusted input. The server binding, the registered remote
and the deterministic item branch decide what may be published. Pushes run from a throwaway bare
repository that only borrows objects, so the worktree's Git config, hooks and filters never run with
host credentials. Nothing here merges, force-pushes, reads a token or writes one anywhere.
"""

from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from uuid import uuid4

from .api_client import APIClient, APIError, quote_segment as _q, repository_remotes
from .charter import ShiftError
from .cli_errors import WorkspaceGitError
from .file_lock import wait_file_lock
from .git import git_text, run_git
from .github import github_repository
from .tool_path import refreshed_path
from .transitions import item_branch, item_digest
from .workspaces import READ_ONLY_GIT_FLAGS, WorkspaceError, WorkspaceManager

CREDENTIAL = "phalanx-writer.json"
REQUEST = "phalanx-publication-request.json"
RECEIPT = "phalanx-publication-receipt.json"
# Dry-run only: this branch is never created.
PROBE_REF = "refs/heads/phalanx/publication-access-check"
MAX_REQUEST_BYTES = 512 * 1024
MAX_RECEIPT_BYTES = 8 * 1024 * 1024
# Bounds on the GitHub text a receipt repeats; the writer follows the URL for the rest.
MAX_COMMENTS, MAX_COMMENT_CHARACTERS = 30, 2000
STAGES = ("publication", "delivery")
TERMINAL = ("completed", "failed", "cancelled")
PR_FIELDS = ("number,url,state,isDraft,title,headRefName,headRefOid,baseRefName,mergeable,mergeStateStatus,"
             "reviewDecision,statusCheckRollup,reviews,comments")
COMMENT_FIELDS = ("reviews", "comments", "reviewComments")
_SHA = re.compile(r"[0-9a-f]{40}")
_TOKEN = re.compile(r"\b(?:gh[a-z]_|github_pat_)\w+")
RETRY_TRIGGER = "the access check passes on this host; rerun the same command, or wait for the next Captain wake"


class PublicationRefused(ShiftError):
    """The request is outside its writer's authority, or needs a change before it can succeed."""


class PublicationBlocked(ShiftError):
    """This process lacks GitHub publication access; the same request can succeed once it is restored."""

    def __init__(self, cause, remedy):
        super().__init__(f"GitHub publication access is missing: {cause} Remedy: {remedy} "
                         f"Retry when {RETRY_TRIGGER}.")


class PublicationFailed(ShiftError):
    """Git failed locally on this host; that is neither a refusal nor evidence about access."""

    retry_trigger = "the local Git error is fixed on this host; rerun the same command, or wait for the next Captain wake"

    def __init__(self, detail):
        super().__init__(f"Local Git failed on this host: {detail}")


class PublicationUnavailable(ShiftError):
    """An outage or unclassified failure; nothing is known about access."""


def _clean(text):
    return _TOKEN.sub("[redacted]", text.strip())[-600:]


def _private_root():
    """A directory in the host user's home; sandboxes commonly let writers write the shared temp directory."""
    try:
        root = Path.home() / ".phalanx" / "publish"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # An existing directory can still be read-only here. Probe it directly: on Windows, tempfile can
        # retry a denied directory almost without end.
        probe = root / f"probe-{uuid4().hex}"
        probe.mkdir()
        probe.rmdir()
    except (OSError, RuntimeError) as error:  # Path.home raises RuntimeError when there is no home.
        raise PublicationBlocked(f"this process cannot create directories in ~/.phalanx/publish ({error}).",
                                 "run this command in the host user's own session, outside an agent sandbox, "
                                 "with a writable home directory.") from error
    return root


def run_gh(*args, body=None):
    """Run the host's gh outside any checkout and return its standard output."""
    path = refreshed_path()
    executable = shutil.which("gh", path=path)
    if executable is None:
        raise PublicationBlocked("the gh CLI was not found on this host's PATH.",
                                 "install gh or add it to the PATH of the host process running this command.")
    env = {**os.environ, "PATH": path, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    try:
        result = subprocess.run([executable, *args], cwd=_private_root(), env=env, capture_output=True,
                                input=b"" if body is None else json.dumps(body).encode(), timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise PublicationUnavailable(f"gh {args[0]} did not complete: {type(error).__name__}") from error
    if result.returncode:
        raise _gh_failure(args[0], _clean(result.stderr.decode("utf-8", errors="replace")))
    return result.stdout.decode("utf-8", errors="replace")


def _gh_failure(command, detail):
    if "Bad credentials" in detail:
        return PublicationBlocked("GitHub rejected the stored gh credential (Bad credentials).",
                                  "renew it on the host with `gh auth refresh` or `gh auth login`.")
    if "Requires authentication" in detail or "gh auth login" in detail:
        # gh sends an anonymous request when it cannot read its stored token, and may call it invalid.
        return PublicationBlocked(
            "gh found no readable credential, so GitHub answered an anonymous request.",
            "run this command in the host user's own session, outside an agent sandbox that hides the "
            "operating system's credential store. If it fails there too, sign in with `gh auth login`.")
    if re.search(r"HTTP (?:403|404)\b", detail) and "rate limit" not in detail.lower():
        return PublicationBlocked(f"the gh account cannot access the repository ({detail}).",
                                  "use a host account with push access to the registered repository.")
    if re.search(r"HTTP 422\b", detail):
        return PublicationRefused(f"GitHub rejected the request: {detail}")
    return PublicationUnavailable(f"gh {command} failed: {detail}")


def _git_failure(detail):
    detail = _clean(detail)
    if re.search(r"could not read (?:Username|Password)|Authentication failed|terminal prompts disabled|"
                 r"NtCreateDirectoryObject|Permission denied \(publickey", detail):
        return PublicationBlocked(
            f"Git could not obtain a credential for the registered remote ({detail}).",
            "run this command in the host user's own session, outside an agent sandbox. If it fails there "
            "too, restore the host's Git credential helper, for example with `gh auth setup-git`.")
    if re.search(r"Permission to .* denied|error: 403", detail):
        return PublicationBlocked(f"the Git account cannot push to the registered repository ({detail}).",
                                  "use a host account with push access.")
    if "rejected]" in detail:
        return PublicationRefused(f"The push was rejected, and this command never uses force. Integrate the "
                                  f"remote branch or fix the reported rule, then review the new head: {detail}")
    return PublicationUnavailable(f"Git push failed: {detail}")


@contextmanager
def _borrowed_objects(objects):
    """A bare repository that reads the item's commits but none of its config, hooks or refs."""
    with tempfile.TemporaryDirectory(dir=_private_root(), ignore_cleanup_errors=True) as directory:
        run_git(directory, "init", "--quiet", "--bare", "--template=", ".", error=PublicationFailed)
        info = Path(directory) / "objects" / "info"
        try:
            info.mkdir(parents=True, exist_ok=True)
            (info / "alternates").write_bytes(os.fsencode(Path(objects).as_posix()) + b"\n")
        except OSError as error:
            raise PublicationFailed(f"cannot prepare {directory}: {error}") from error
        yield directory


def _push(repository, remote, head, ref, *, dry_run=False):
    result = run_git(repository, "--git-dir=.", "-c", "credential.interactive=false", "push", "--porcelain",
                     *(["--dry-run"] if dry_run else []), remote, f"{head}:{ref}", check=False,
                     error=PublicationUnavailable, timeout=60 if dry_run else 300,
                     # Git's credential helper is often gh itself.
                     extra_env={"PATH": refreshed_path(), "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    output = result.stdout.decode("utf-8", errors="replace")
    if result.returncode:
        # Porcelain reports a rejected ref on stdout and everything else on stderr.
        raise _git_failure(result.stderr.decode("utf-8", errors="replace") + output)
    return output


def _check_account(repository, gh):
    permissions = json.loads(gh("api", f"repos/{repository}")).get("permissions") or {}
    if not permissions.get("push"):
        raise PublicationBlocked(f"the gh account has no push permission on {repository}.",
                                 "use a host account with push access.")


def check_access(remote, objects, commit, *, gh=run_gh):
    """Verify gh and Git push access without changing GitHub; return None for a non-GitHub remote.

    Missing access raises PublicationBlocked. An outage or a local Git failure is reported, not raised:
    it says nothing about access and must not stop work from starting.
    """
    repository = github_repository(remote)
    if repository is None:
        return None
    try:
        _check_account(repository, gh)
        with _borrowed_objects(objects) as scratch:
            _push(scratch, remote, commit, PROBE_REF, dry_run=True)
    except PublicationBlocked:
        raise
    except PublicationFailed as error:
        return {"status": "failed", "reason": _clean(str(error)),
                "retry_trigger": "the local Git error is fixed on this host; `shift publish` then runs normally"}
    except ValueError as error:
        return {"status": "unverified", "reason": _clean(str(error))}
    return {"status": "verified"}


def authorize(binding, head):
    """Refuse unless this live writer may publish exactly this reviewed head now."""
    state, writer = binding["state"], binding["writer"]
    if writer.get("ended_at") or writer["state"] == "ended" or state["status"] in TERMINAL:
        raise PublicationRefused("The writer or its execution has ended")
    if not writer.get("confirmed_at"):
        raise PublicationRefused("The writer's session is not confirmed")
    if state.get("stopping"):
        raise PublicationRefused("A stop is pending; reconcile it instead of publishing")
    if state["stage"] not in STAGES:
        raise PublicationRefused(f"Stage {state['stage']} cannot publish; finish self-review first")
    if state["status"] == "waiting_for_input":
        raise PublicationRefused("The execution is waiting for an answer")
    if state["stage"] == "publication" and state["status"] != "running":
        raise PublicationRefused("Publication is held or queued; clear a resolved hold with `work wait --clear`, "
                                 "then run `work next`")
    if writer.get("building"):
        raise PublicationRefused("Rework is in progress; review it and pin the head with `work capacity delivering`")
    reviewed = writer.get("handoff_head") or state.get("candidate")
    if not isinstance(head, str) or not _SHA.fullmatch(head) or head != reviewed:
        raise PublicationRefused(f"Head {head} is not the reviewed head {reviewed}")


def _write(path, data):
    """Replace the file atomically; never write through a link the sandbox could have planted."""
    descriptor, temporary = tempfile.mkstemp(prefix=path.name, dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _read(path, limit=MAX_REQUEST_BYTES):
    """Read a small regular JSON object, or None. Never echo content: a link could name a secret."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise PublicationRefused(f"{path.name} must be a regular file of at most {limit} bytes")
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        if isinstance(error, ShiftError):
            raise
        raise PublicationRefused(f"{path.name} is not readable JSON") from None
    if not isinstance(data, dict):
        raise PublicationRefused(f"{path.name} must hold a JSON object")
    return data


def pending(git_dir):
    """Return the unanswered request in this Git directory, if any."""
    request = _read(git_dir / REQUEST)
    try:
        receipt = _read(git_dir / RECEIPT, MAX_RECEIPT_BYTES) if request else None
    except PublicationRefused:
        receipt = None  # An unreadable receipt answers nothing; the next one replaces it.
    answered = receipt and receipt.get("request_id") == request.get("id") and receipt.get("outcome") != "retry"
    return None if answered else request


def _valid_text(title, body):
    return (isinstance(title, str) and title.strip() and len(title) <= 256 and title.isprintable()
            and isinstance(body, str) and body.strip())


def request(api, git_path, *, title=None, body=None):
    """Writer side: record a request for the host. Omitted text keeps the previous request's."""
    target = git_path(REQUEST)
    previous = _read(target) or {}
    title = previous.get("title") if title is None else title
    body = previous.get("body") if body is None else body
    if not _valid_text(title, body):
        raise ValueError("The first request needs --title (one line, at most 256 characters) and --body-file")
    binding = api("/v1/writer")
    branch = git_text(None, "symbolic-ref", "--quiet", "HEAD", error=ValueError).strip()
    if branch != f"refs/heads/{item_branch(binding['item_id'])}":
        raise PublicationRefused(f"{branch} is not the prepared branch {item_branch(binding['item_id'])}")
    head = git_text(None, "rev-parse", "--verify", "HEAD^{commit}", error=ValueError).strip()
    authorize(binding, head)
    data = {"id": uuid4().hex, "nonce": binding["writer"]["nonce"], "execution_id": binding["id"], "head": head,
            "title": title, "body": body, "requested_at": datetime.now(UTC).isoformat(timespec="seconds")}
    _write(target, data)
    api("/v1/writer/progress", body={"note": f"Host publication requested for reviewed head {head}"})
    return {"request_id": data["id"], "head": head, "branch": branch.removeprefix("refs/heads/"),
            "next": "The Captain runs `shift publish` on the host. Read the receipt with `work publish --show`."}


def show(git_path):
    """Writer side: the current request and the host's answer to it."""
    current = _read(git_path(REQUEST))
    if current is None:
        raise ValueError("No publication request is recorded in this worktree")
    receipt = _read(git_path(RECEIPT), MAX_RECEIPT_BYTES)
    answered = receipt is not None and receipt.get("request_id") == current.get("id")
    return {"request": {key: current.get(key) for key in ("id", "head", "title", "requested_at")},
            "receipt": receipt if answered else None}


def _pull_request(gh, repository, branch, base, request, state, created_at):
    """Open or update the item's single PR and return its URL."""
    owner = repository.split("/")[0]
    rows = json.loads(gh("api", "--method", "GET", f"repos/{repository}/pulls", "-f", "state=all",
                         "-f", f"head={owner}:{branch}", "-f", "per_page=100"))
    rows = [row for row in rows if row["head"]["ref"] == branch
            and ((row["head"].get("repo") or {}).get("full_name") or "").lower() == repository]
    opened = [row for row in rows if row["state"] == "open"]
    primary = state.get("primary_pr")
    if len(opened) > 1 or (opened and primary and opened[0]["html_url"].lower() != primary.lower()):
        raise PublicationRefused("The branch has an open PR other than the registered primary; reconcile: "
                                 + ", ".join(row["html_url"] for row in opened))
    wanted = {"title": request["title"], "body": request["body"], "base": base}
    if opened:
        row = opened[0]
        if (row["title"], row["body"], row["base"]["ref"]) != (wanted["title"], wanted["body"], base):
            gh("api", "--method", "PATCH", f"repos/{repository}/pulls/{row['number']}", "--input", "-", body=wanted)
        if row["draft"] and state["publication_mode"] == "ready":
            gh("pr", "ready", row["html_url"])
        return row["html_url"]
    # An earlier execution's closed PR does not count; one from this execution needs a decision.
    closed = [row["html_url"] for row in rows
              if row["html_url"] == primary or datetime.fromisoformat(row["created_at"]) >= created_at]
    if closed or primary:
        raise PublicationRefused(f"This execution's PR is already closed or merged: {', '.join(closed) or primary}. "
                                 "Reconcile it instead of opening another")
    return json.loads(gh("api", "--method", "POST", f"repos/{repository}/pulls", "--input", "-", body={
        **wanted, "head": branch, "draft": state["publication_mode"] != "ready"}))["html_url"]


def _bounded(rows):
    """The latest comments with long text cut, given oldest first."""
    return [{**row, "body": row["body"][:MAX_COMMENT_CHARACTERS] + " [truncated]"}
            if len(row.get("body") or "") > MAX_COMMENT_CHARACTERS else row for row in rows[-MAX_COMMENTS:]]


def _deliver(binding_now, request, manager, common, remote, branch, base, gh):
    repository, head = github_repository(remote), request["head"]
    _check_account(repository, gh)
    with _borrowed_objects(common / "objects") as scratch:
        # Read authority again right before each effect, so a stop or ended writer wins.
        authorize(binding_now(), head)
        output = _push(scratch, remote, head, f"refs/heads/{branch}")
    binding = binding_now()
    authorize(binding, head)
    url = _pull_request(gh, repository, branch, base, request, binding["state"],
                        datetime.fromisoformat(binding["created_at"]))
    pull = json.loads(gh("pr", "view", url, "--json", PR_FIELDS))
    comments = json.loads(gh("api", "--method", "GET", f"repos/{repository}/pulls/{pull['number']}/comments",
                             "-f", "sort=created", "-f", "direction=desc", "-f", "per_page=100"))
    pull["reviewComments"] = [{key: row.get(key) for key in ("html_url", "path", "line", "commit_id", "body")}
                              for row in reversed(comments)]
    pull["omitted"] = {key: max(0, len(pull.get(key) or []) - MAX_COMMENTS) for key in COMMENT_FIELDS}
    pull.update({key: _bounded(pull.get(key) or []) for key in COMMENT_FIELDS})
    return {"outcome": "published", "head": head, "branch": branch, "pushed": "[up to date]" not in output,
            # GitHub can show the previous head for a moment after a push; request again if so.
            "pr_head_matches": pull["headRefOid"] == head, "pr": pull}


def publish(api, config, captain_id, item_id, *, gh=run_gh, client=APIClient):
    """Host side: verify and carry out one item's pending request, and leave the writer a receipt."""
    if config.get("workspace_read_only"):
        raise ShiftError("Host publication needs a Captain with a writable workspace")
    if api(f"/v1/captains/{_q(captain_id)}")["state"] == "ended":
        raise ShiftError(f"Captain {captain_id} has ended; publish as a live Captain")
    item = api(f"/v1/items/{_q(item_id)}")
    remote = repository_remotes(api).get(item["repository_id"])
    mapping = config["repositories"].get(item["repository_id"])
    if github_repository(remote or "") is None or not mapping:
        raise ShiftError("Host publication needs a registered GitHub repository mapped on this runner")
    manager = WorkspaceManager(Path(mapping["checkout"]), remote, Path(config["worktrees"]))
    common = manager.verify_checkout()
    worktree, branch, _ = manager.reserved_location(common, item_id)
    with wait_file_lock(manager.root / f".phalanx-publish-{item_digest(item_id)[:16]}.lock", error=ShiftError):
        unverified = tip = None
        try:
            # Without this flag, hostile config can make Git run a helper to fetch a missing commit.
            git_dir, tip = manager.worktree_identity(worktree, branch, common, git_flags=READ_ONLY_GIT_FLAGS)
        except WorkspaceError as error:
            unverified = (PublicationFailed(error) if isinstance(error, WorkspaceGitError) else
                          PublicationRefused(f"The worktree is not on its prepared branch {branch}: {error}"))
            git_dir = common / "worktrees" / worktree.name
            if not git_dir.is_dir() or git_dir.resolve() != git_dir:
                raise unverified from error
        current = pending(git_dir)
        if current is None:
            return {"item_id": item_id, "outcome": "nothing_pending"}
        credential = _read(git_dir / CREDENTIAL) or {}

        def binding_now():
            if not isinstance(credential.get("token"), str) or not credential["token"]:
                raise PublicationRefused("The worktree has no writer credential")
            try:
                # The configured API only: the credential file's own base_url is sandbox-writable.
                binding = client(config["base_url"], credential["token"]).call("/v1/writer")
            except APIError as error:
                if error.status in (401, 403):
                    raise PublicationRefused("The writer credential is retired; its writer has ended") from error
                raise
            if (binding["item_id"] != item_id or binding["id"] != item["execution"]["id"]
                    or current.get("execution_id") != binding["id"]
                    or current.get("nonce") != binding["writer"]["nonce"]):
                raise PublicationRefused("The request does not belong to this item's live writer and execution")
            return binding

        try:
            if unverified:
                raise unverified
            if not _valid_text(current.get("title"), current.get("body")):
                raise PublicationRefused("The request needs a one-line title and a body")
            authorize(binding_now(), current.get("head"))
            if tip != current["head"]:
                raise PublicationRefused(f"The prepared branch is at {tip}, not the requested head")
            result = _deliver(binding_now, current, manager, common, remote, branch,
                              item.get("target_branch") or mapping["base_branch"], gh)
        except PublicationRefused as error:
            result = {"outcome": "refused", "reason": str(error)}
        except (ShiftError, APIError, KeyError, TypeError, ValueError) as error:
            # Anything else may be transient or partly applied. The same request replays safely.
            result = {"outcome": "retry", "reason": _TOKEN.sub("[redacted]", str(error) or type(error).__name__),
                      "retry_trigger": getattr(error, "retry_trigger", RETRY_TRIGGER)}
        _write(git_dir / RECEIPT, {"request_id": current.get("id"), **result,
                                   "at": datetime.now(UTC).isoformat(timespec="seconds")})
    if result["outcome"] == "published":
        execution = item["execution"]["id"]
        action = {"action": "Published for a sandboxed writer",
                  "reason": f"Reviewed head {result['head']} on {branch}: {result['pr']['url']}"}
        try:
            # One record per head and PR, whichever Captain made it: refreshing checks changes nothing.
            timeline = api(f"/v1/items/{_q(item_id)}/executions/{_q(execution)}/timeline")
            if not any(event["event"] == "captain_action" and action.items() <= event["details"].items()
                       for event in timeline):
                api(f"/v1/items/{_q(item_id)}/captain-actions", body={"captain_id": captain_id, **action},
                    key=f"host-publication-{execution}-{result['head']}-{captain_id}")
        except APIError as error:
            result = {**result, "attribution_error": _clean(str(error))}
    return {"item_id": item_id, **result}


def required_actions(config, items, captain_id, remotes):
    """Pending requests in this host's worktrees, whichever Captain launched the writer."""
    actions, roots = [], {}
    for item in items:
        writer, repository = item["writer"], item["repository_id"]
        mapping = config["repositories"].get(repository)
        if not writer or item["stage"] not in STAGES or not mapping:
            continue
        try:
            if repository not in roots:
                manager = WorkspaceManager(Path(mapping["checkout"]), remotes[repository], Path(config["worktrees"]))
                roots[repository] = manager, manager.verify_checkout()
            manager, common = roots[repository]
            path = manager.reserved_location(common, item["item_id"])[0]
            current = pending(common / "worktrees" / path.name)
        except (KeyError, OSError, ShiftError, WorkspaceError):
            continue
        if current is not None:
            actions.append({"item_id": item["item_id"], "execution_id": item["execution_id"],
                            "action": f"On the host, outside any agent sandbox, run phx shift publish --captain "
                                      f"{captain_id} --item {item['item_id']}"})
    return actions
