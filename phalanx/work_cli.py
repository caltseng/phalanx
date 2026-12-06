"""`phx work`: a registered worker session's commands, authenticated by its writer token.

The Captain writes {"token", "base_url"} to $(git rev-parse --git-path phalanx-writer.json) in the
item's worktree. The file is a credential under the git directory, never committed or pasted.
"""

from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import time

from .api_client import APIClient, APIError, quote_segment
from .git import git_text
from .json_utils import print_json
from .workspaces import owner_ref

CREDENTIAL = "phalanx-writer.json"
RETIRED = "phalanx-writer-retired.json"
TERMINAL = {"completed", "failed", "cancelled"}
# Pauses between resends of the identical result request after an unknown outcome.
RESULT_RESEND_DELAYS = (1, 3)


class WriterRetired(ValueError):
    """This writer's credential no longer authenticates; the session must stop calling the API."""


def git_path(cwd, name):
    try:
        path = git_text(cwd, "rev-parse", "--git-path", name, error=ValueError).strip()
    except ValueError as error:
        raise ValueError("phx work must run inside the item's git worktree") from error
    return Path(cwd or ".") / path


def _digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def retired_message(reason):
    return (f"This writer's credential is retired: {reason}. Its execution has ended, was stopped "
            "or the writer was replaced. Stop: make no further `work` calls (no status, progress "
            "or result retries). Reconcile any in-flight effects, then notify the Captain to stop this "
            "session and confirm outcomes from the item timeline. Never revive the credential.")


def check_retired(marker, token):
    """Refuse locally, without calling the API, once this exact credential was seen retired."""
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(record, dict) and record.get("token_sha256") == _digest(token):
        raise WriterRetired(retired_message(f"{record.get('reason')} (recorded {record.get('retired_at')})"))


def record_retired(token, reason, cwd=None):
    """Remember, beside the credential, that this exact token no longer authenticates."""
    record = {"token_sha256": _digest(token), "reason": reason,
              "retired_at": datetime.now(UTC).isoformat(timespec="seconds")}
    try:
        git_path(cwd, RETIRED).write_text(json.dumps(record), encoding="utf-8")
    except (OSError, ValueError):
        pass


def guarded(call, token):
    """Wrap writer API calls: a 401 or a terminal response retires this credential locally."""

    def api(route, **options):
        try:
            result = call(route, **options)
        except APIError as error:
            if error.status == 401:
                reason = f"HTTP 401 for {route}"
                record_retired(token, reason)
                raise WriterRetired(retired_message(reason)) from error
            raise
        if isinstance(result, dict):
            status = (result.get("state") or {}).get("status")
            ended = (result.get("writer") or {}).get("ended_at")
            if status in TERMINAL or ended:
                record_retired(token, f"execution {status or 'ended'} per {route}")
        return result

    return api


def credential(cwd=None):
    path = git_path(cwd, CREDENTIAL)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError(f"No writer credential at {path}; the Captain writes it at registration") from error
    if not isinstance(data, dict) or not data.get("token") or not data.get("base_url"):
        raise ValueError(f"{path} must hold a token and base_url")
    check_retired(git_path(cwd, RETIRED), data["token"])
    return data["base_url"], data["token"]


def refuse_base_candidate(candidate, cwd=None):
    """Refuse a development candidate that is still the commit the workspace was prepared from."""
    if not isinstance(candidate, str) or not candidate:
        return
    try:
        top = git_text(cwd, "rev-parse", "--show-toplevel", error=ValueError).strip()
        refs = git_text(cwd, "for-each-ref", "--format=%(objectname)", owner_ref(Path(top).resolve()),
                        error=ValueError).split()
        resolved = git_text(cwd, "rev-parse", "--verify", "--quiet", "--end-of-options",
                            f"{candidate}^{{commit}}", error=ValueError).strip()
    except ValueError:
        return
    if refs and resolved == refs[0]:
        raise ValueError(
            f"Candidate {candidate} is the unchanged base this worktree was prepared from, so no work "
            "was committed. Commit the development changes (if `git commit` failed, check "
            "`git config user.name` and `user.email`) and submit the new HEAD. Nothing was posted.")


def post_result(api, attempt, payload, key=None):
    """Post the pinned attempt's result or a version-pinned attempt-free delivery question.

    The attempt is pinned by the caller, so a resend after a lost reply can never land on the
    next stage: once the attempt has ended, the post is refused instead. Attempt-free questions
    require a fresh delivery external wait; an already-open question is not renewed. An unknown
    outcome (no response or HTTP 5xx) is resent a bounded number of times with the identical body
    and idempotency key, so an accepted first send replays its receipt; a 409 is never resent.
    """
    binding = api("/v1/writer")
    if attempt is None and not (
        binding["state"]["stage"] == "delivery"
        and binding["state"]["status"] == "waiting_for_external"
        and payload.get("outcome") == "needs_input"
    ):
        raise ValueError("An attempt ID is required except for a delivery question during an external wait")
    if binding["writer"]["attempt_id"] != attempt:
        raise ValueError(f"Attempt {attempt} is not open; its result may already be accepted. "
                         "Check `phx work status` before posting again")
    if binding["state"]["stage"] == "development" and payload.get("outcome") == "succeeded":
        refuse_base_candidate(payload.get("candidate"))
    body = {"attempt_id": attempt, "stage": binding["state"]["stage"],
            "expected_version": binding["version"], **payload}
    route = (f"/v1/items/{quote_segment(binding['item_id'])}"
             f"/executions/{quote_segment(binding['id'])}/result")
    default_key = f"{attempt}-result" if attempt else f"{binding['id']}-question-{binding['version']}"
    key = key or default_key
    resent = False
    for delay in (*RESULT_RESEND_DELAYS, None):
        try:
            return api(route, body=body, key=key)
        except APIError as error:
            if error.status == 409 and resent:
                raise ValueError(
                    f"Resent result rejected with HTTP 409: {error.detail}. An earlier send's acceptance "
                    "is unknown. Do not resend: run `work status` and reconcile before acting."
                ) from error
            if error.status == 409:
                raise ValueError(
                    f"Result rejected with HTTP 409: {error.detail} (stage {body['stage']}, "
                    f"version {body['expected_version']}). Nothing was recorded. Do not resend it unchanged: "
                    "run `work status` first. If the attempt ended, reconcile what ended it; if only the "
                    "version moved, resubmit once; otherwise fix the result for the stated reason."
                ) from error
            # Only an unknown outcome is resent: the identical body and key replay any acceptance.
            if delay is None or not (error.status is None or error.status >= 500):
                raise
        time.sleep(delay)
        resent = True


def add_work_command(commands):
    work = commands.add_parser("work", help="a registered worker session's commands (writer token)")
    actions = work.add_subparsers(dest="work_command", required=True)
    actions.add_parser("status", help="show this writer, its execution and open attempt")
    actions.add_parser("next", help="open the next stage's attempt, or show the open one")
    capacity = actions.add_parser("capacity", help="acquire Building before rework, or return to delivery")
    capacity.add_argument("phase", choices=("building", "delivering"))
    progress = actions.add_parser("progress", help="record progress, with an optional note")
    progress.add_argument("--note")
    usage = actions.add_parser("usage", help="submit optional native cumulative usage; never advances work")
    usage.add_argument("--file", type=Path, required=True, help="allowlisted usage snapshot JSON")
    result = actions.add_parser("result", help="post the open attempt's stage result")
    result.add_argument("--attempt", required=True, help="the attempt ID from `phx work next` or status")
    result.add_argument("--file", type=Path, required=True,
                        help="JSON result body; stage and expected_version are filled in")
    result.add_argument("--key", help="idempotency key; defaults to one per attempt")
    question = actions.add_parser("question", help="ask the owner or Captain a question (needs_input)")
    question.add_argument("prompt")
    question.add_argument("--attempt", help="the current attempt ID; omit only during a delivery external wait")
    question.add_argument("--handoff", required=True, help="context a fresh session needs to resume")
    question.add_argument("--option", action="append", default=[], dest="options")
    question.add_argument("--default", dest="proposed_default")
    question.add_argument("--key", help="idempotency key; defaults to one per attempt or delivery version")


def run_work(args):
    base_url, token = credential()
    api = guarded(APIClient(base_url, token).call, token)
    if args.work_command == "status":
        result = api("/v1/writer")
    elif args.work_command == "next":
        result = api("/v1/writer/attempt", method="POST")
    elif args.work_command == "capacity":
        current = api("/v1/writer")
        body = {"phase": args.phase, "expected_revision": current["writer"]["capacity_revision"]}
        if args.phase == "delivering" and current["writer"]["building"]:
            try:
                body["handoff_head"] = git_text(None, "rev-parse", "HEAD", error=ValueError).strip()
            except ValueError as error:
                raise ValueError("Cannot read the reviewed commit for the publication handoff") from error
        result = api("/v1/writer/capacity", body=body)
    elif args.work_command == "progress":
        result = api("/v1/writer/progress", body={"note": args.note})
    elif args.work_command == "usage":
        payload = json.loads(args.file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("The usage file must hold a JSON object")
        result = api("/v1/writer/usage", body=payload)
    elif args.work_command == "result":
        payload = json.loads(args.file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("The result file must hold a JSON object")
        result = post_result(api, args.attempt, payload, args.key)
    else:
        question = {"prompt": args.prompt, "options": args.options, "handoff": args.handoff}
        if args.proposed_default:
            question["proposed_default"] = args.proposed_default
        result = post_result(api, args.attempt,
                             {"outcome": "needs_input", "question": question}, args.key)
    print_json(result)
