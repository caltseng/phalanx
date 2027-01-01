"""`phx work`: a registered worker session's commands, authenticated by its writer token.

The Captain writes {"token", "base_url"} to $(git rev-parse --git-path phalanx-writer.json) in the
item's worktree. The file is a credential under the git directory, never committed or pasted.
"""

from datetime import UTC, datetime
import hashlib
import json
from os.path import normpath
from pathlib import Path
import re
import sys
import time

from .api_client import APIClient, APIError, quote_segment
from .flaky import WINDOW, classify, evidence_time, flag_kind, signal_text
from .git import git_text
from .issue_closure import delivered_issue_snapshot
from .json_utils import print_json
from .workspaces import owner_ref

CREDENTIAL = "phalanx-writer.json"
RETIRED = "phalanx-writer-retired.json"
# The canonical kickoff `shift launch` stages beside the credential; `work kickoff` prints it.
KICKOFF = "phalanx-writer-kickoff.md"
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


def staged_kickoff(expected_sha256, cwd=None):
    """Return the launch's staged kickoff after verifying its digest and this worktree's writer nonce."""
    path = git_path(cwd, KICKOFF)
    try:
        data = path.read_bytes()
    except FileNotFoundError as error:
        raise ValueError(f"No staged kickoff at {path}; ask the Captain to replay its launch") from error
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected_sha256.strip().lower():
        raise ValueError(f"Staged kickoff digest {digest} does not match {expected_sha256}; stop and ask the "
                         "Captain to replay its launch. Do not work from another kickoff.")
    try:
        nonce = json.loads(git_path(cwd, CREDENTIAL).read_text(encoding="utf-8")).get("nonce")
    except (OSError, ValueError, AttributeError):
        nonce = None
    text = data.decode("utf-8")
    if not isinstance(nonce, str) or not nonce or f"- Writer nonce: {nonce}\n" not in text:
        raise ValueError("The staged kickoff does not carry this worktree's writer nonce; stop and ask the "
                         "Captain to reconcile the launch")
    return text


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


def post_result(api, attempt, payload, key=None, *, version=None):
    """Post a pinned attempt result or a version-pinned delivery control.

    The attempt is pinned by the caller, so a resend after a lost reply can never land on the
    next stage: once the attempt has ended, the post is refused instead. Attempt-free delivery
    controls require the matching state. An unknown
    outcome (no response or HTTP 5xx) is resent a bounded number of times with the identical body
    and idempotency key, so an accepted first send replays its receipt; a 409 is never resent.
    """
    binding = api("/v1/writer")
    if version is not None and binding["version"] != version:
        raise ValueError("The inspected wait version changed; read status before taking action")
    outcome = payload.get("outcome")
    if attempt is None:
        state = binding["state"]
        expected_status = {"question_obsolete": "waiting_for_input", "needs_input": "waiting_for_external",
                           "external_wait": "waiting_for_external"}.get(outcome)
        work_hold = (outcome == "external_wait" and state["stage"] != "delivery"
                     and state["status"] in {"queued", "waiting_for_external"})
        delivery_control = state["stage"] == "delivery" and (
            state["status"] == expected_status
            or (state["status"] == "running" and outcome == "external_wait" and payload.get("wait") is not None)
        )
        if not (work_hold or delivery_control):
            raise ValueError("An attempt ID is required except for a delivery control in its matching state "
                             "or a work hold on queued or held work before delivery")
    if binding["writer"]["attempt_id"] != attempt:
        if attempt is None:
            raise ValueError("An attempt is open; pass its ID from `phx work status` with --attempt")
        raise ValueError(f"Attempt {attempt} is not open; its result may already be accepted. "
                         "Check `phx work status` before posting again")
    if binding["state"]["stage"] == "development" and payload.get("outcome") == "succeeded":
        refuse_base_candidate(payload.get("candidate"))
    body = {"attempt_id": attempt, "stage": binding["state"]["stage"],
            "expected_version": binding["version"], **payload}
    route = (f"/v1/items/{quote_segment(binding['item_id'])}"
             f"/executions/{quote_segment(binding['id'])}/result")
    control = "question" if outcome == "needs_input" else outcome
    default_key = f"{attempt}-result" if attempt else f"{binding['id']}-{control}-{binding['version']}"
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


def _diff_path(path):
    """Normalize Windows drive and UNC aliases without resolving missing Git paths."""
    path = Path(normpath(path))
    if path.drive.upper().startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + str(path)[8:])
    if path.drive.startswith("\\\\?\\") and re.fullmatch(r"[A-Za-z]:", path.drive[4:]):
        return Path(str(path)[4:])
    return path


def check_failure(api, args, cwd=None):
    """Classify a failing required check against the diff, record it, and hold delivery if unrelated.

    The progress note carries the classification and, when unrelated, the structured flaky signal
    the reconciler deduplicates. A red check also gets a delivery hold naming the quarantine item.
    """
    if not re.fullmatch(r"[0-9a-f]{40}", args.head):
        raise ValueError("--head must be the full PR head SHA")
    now = datetime.now(UTC)
    failed_at = evidence_time(args.failed_at)
    if not failed_at or not now - WINDOW <= failed_at <= now or not args.failure_evidence.strip():
        raise ValueError("Supply the actual failure time (with timezone, within seven days) and the named test's failing assertion or step")
    try:
        root = Path(git_text(cwd, "rev-parse", "--show-toplevel", error=ValueError).rstrip("\r\n"))
        changed = git_text(root, "diff", "--no-renames", "--name-only", "-z",
                           f"{args.base}...{args.head}", "--", error=ValueError).split("\0")
    except ValueError as error:
        raise ValueError(f"Cannot diff {args.base}...{args.head}; fetch both and retry. Nothing was posted") from error
    diff_root = _diff_path(root)
    try:
        paths = [_diff_path(diff_root / path).relative_to(diff_root) for path in args.test_paths if path]
    except ValueError as error:
        raise ValueError(f"--test-path must be inside the worktree: {error}. Nothing was posted") from error
    verdict = classify(paths, changed, imports_complete=args.imports_complete,
                       recent_failures=args.recent_failures, rerun=args.rerun)
    unrelated = verdict["classification"] == "unrelated"
    kind = flag_kind(args.repository, args.test_id)
    signal = {"repository": args.repository, "check": args.check, "test_id": args.test_id,
              "run_urls": args.run_urls, "head": args.head, "flag": kind,
              "failed_at": failed_at.isoformat(), "failure_evidence": args.failure_evidence.strip()}
    if args.runner:
        signal["runner"] = args.runner
    if args.quarantine_item:
        signal["quarantine_item"] = args.quarantine_item
    note = (f"Required check {args.check} failed on {args.head}: {verdict['classification']} to this diff "
            f"(test {args.test_id}). Evidence: {'; '.join(verdict['evidence'])}.")
    if unrelated:
        note += " " + signal_text(signal)
    api("/v1/writer/progress", body={"note": note})
    binding = api("/v1/writer")
    hold = None
    if unrelated and args.rerun != "passed":
        state = binding["state"]
        if (state["stage"], state["status"]) != ("delivery", "waiting_for_external"):
            hold = "not recorded: hold delivery with this command once delivery is waiting on GitHub"
        else:
            owner = f"quarantine item {args.quarantine_item}" if args.quarantine_item else f"the quarantine item for {kind}"
            wait = {"reason": f"Captain ({owner}): required check {args.check} fails for a test unrelated "
                              f"to this diff. {signal_text(signal)}",
                    "trigger": f"{args.test_id} is quarantined on the base, or {args.check} passes on {args.head}"}
            hold = post_result(api, None, {"outcome": "external_wait", "wait": wait}, version=binding["version"])
    return {**verdict, "flag": kind, "hold": hold}


def configure_work_parser(work):
    actions = work.add_subparsers(dest="work_command", required=True)
    actions.add_parser("status", help="show this writer, its execution and open attempt")
    kickoff = actions.add_parser("kickoff", help="print the launch's canonical kickoff after verifying it")
    kickoff.add_argument("--sha256", required=True, help="the kickoff digest named in the launch prompt")
    snapshot = actions.add_parser("issue-snapshot", help="read a source issue and its complete comment snapshot")
    snapshot.add_argument("repository", help="canonical source issue owner/repo")
    snapshot.add_argument("number", type=int)
    actions.add_parser("next", help="open the next stage's attempt, or show the open one")
    stop = actions.add_parser("stop-confirmed", help="confirm a pending stop and end this writer")
    stop.add_argument("--no-outstanding-effects", action="store_true", required=True,
                      help="attest that no actions remain in flight and all external effects are reconciled")
    capacity = actions.add_parser("capacity", help="acquire Building before rework, or return to delivery")
    capacity.add_argument("phase", choices=("building", "delivering"))
    compare = actions.add_parser("compare-base", help="verify path disjointness for review only")
    compare.add_argument("old_base")
    compare.add_argument("new_base")
    compare.add_argument("head")
    integration = actions.add_parser("verify-integration-base",
                                     help="verify that the CI-tested PR head includes the live base")
    integration.add_argument("live_base")
    integration.add_argument("checked_head")
    review = actions.add_parser("review", help="record an independent verdict on the exact primary PR head")
    pre_merge = actions.add_parser("pre-merge", help="check the primary PR's exact-head review and source-issue gates")
    request_merge = actions.add_parser("request-merge", help="ask the host to merge the exact reviewed head, "
                                                             "when this sandbox has no GitHub access")
    for action in (review, pre_merge, request_merge):
        action.add_argument("--pr", required=True, help="registered primary PR URL")
        action.add_argument("--head", required=True, help="full head SHA verified on GitHub")
    review.add_argument("--reviewer-type", choices=("agent", "human"), required=True)
    review.add_argument("--reviewer-id", required=True, help="identity from the independent review source")
    review.add_argument("--independent", action="store_true", required=True, help="attest that the reviewer did not author the change")
    review.add_argument("--verdict", choices=("APPROVE", "CHANGES_REQUIRED", "INCONCLUSIVE"), required=True)
    review.add_argument("--scope", required=True, help="what the reviewer inspected")
    review.add_argument("--source", required=True, help="stable reference to this specific independent verdict")
    pre_merge.add_argument("--require-review", action="store_true", help="retain the applicable independent review requirement")
    pre_merge.add_argument("--auto", action="store_true", help="check before enabling protected auto-merge")
    progress = actions.add_parser("progress", help="record progress, with an optional note")
    progress.add_argument("--note")
    usage = actions.add_parser("usage", help="submit optional native cumulative usage; never advances work")
    from .usage_collection import add_usage_arguments

    add_usage_arguments(usage)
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
    question.add_argument("--decision-head", help="full PR head for a revocable exact-head release decision only")
    question.add_argument("--key", help="idempotency key; defaults to one per attempt or delivery version")
    wait = actions.add_parser("wait", help="record or clear a concrete external blocker during ready delivery, "
                                           "or an owner-directed hold before delivery")
    wait.add_argument("--version", type=int, required=True, help="inspected execution version")
    wait.add_argument("--attempt", help="the open attempt to park under the hold; omit when no attempt is open")
    wait.add_argument("--reason")
    wait.add_argument("--actor", help="role responsible for the next action")
    wait.add_argument("--trigger", help="observable event that resumes the work")
    wait.add_argument("--clear", action="store_true", help="restore normal GitHub observation, or requeue held work")
    rework = actions.add_parser("resume-rework", help="retire an obsolete exact-head delivery question without a reply")
    rework.add_argument("--version", type=int, required=True, help="inspected active question version")
    rework.add_argument("--decision-head", required=True, help="full PR head named by the question")
    rework.add_argument("--reason", required=True, help="fresh evidence the decision no longer applies and code needs rework")
    failure = actions.add_parser("check-failure", help="classify a failing required check; hold delivery if unrelated")
    failure.add_argument("--repository", required=True, help="the kickoff's Phalanx repository ID")
    failure.add_argument("--base", required=True, help="target ref the diff is taken from, such as origin/main")
    failure.add_argument("--head", required=True, help="full PR head SHA the check failed on")
    failure.add_argument("--check", required=True, help="failing required check name")
    failure.add_argument("--test", required=True, dest="test_id", help="stable failing test ID")
    failure.add_argument("--run-url", action="append", required=True, dest="run_urls", help="failing run URL")
    failure.add_argument("--failed-at", required=True, help="actual completion time of the failed job (ISO 8601)")
    failure.add_argument("--failure-evidence", required=True, help="exact failing assertion or step for this test, verified in the first run URL")
    failure.add_argument("--test-path", action="append", default=[], dest="test_paths",
                         help="a worktree-relative or absolute path to the test, a fixture or helper, "
                              "or code they import")
    failure.add_argument("--imports-complete", action="store_true",
                         help="attest that --test-path covers the test, all fixtures and helpers, "
                              "and all code they import; a lone file does not qualify")
    failure.add_argument("--recent-failure", action="append", default=[], dest="recent_failures",
                         help="run URL where the same test failed on the base or another PR within 7 days")
    failure.add_argument("--rerun", choices=("passed", "failed"), help="the single same-head diagnostic rerun")
    failure.add_argument("--runner", help="runner class or CPU, if known")
    failure.add_argument("--quarantine-item", help="the quarantine item, once the Captain names it")
    publish = actions.add_parser("publish", help="ask the host to push the reviewed head and open or update its PR, "
                                                 "when this sandbox has no GitHub access")
    publish.add_argument("--title", help="complete PR title; omit to keep the previous request's")
    publish.add_argument("--body-file", type=Path, help="complete PR body; omit to keep the previous request's")
    publish.add_argument("--show", action="store_true", help="show the request and the host's receipt")
    actions.add_parser("client", help="show the Phalanx client this command runs; needs no credential")
    return actions


def client_info():
    """The client this work command runs: its package, work subcommands and shift prompts."""
    from argparse import ArgumentParser
    from .shift_cli import PROMPTS

    return {"phalanx": str(Path(__file__).resolve().parent),
            "work_commands": sorted(configure_work_parser(ArgumentParser()).choices),
            "prompts": sorted(PROMPTS)}


def run_work(args):
    if args.work_command == "client":
        print_json(client_info())
        return
    if args.work_command == "compare-base":
        from .review_base import verify_base_advance

        verify_base_advance(None, args.old_base, args.new_base, args.head)
        print_json({"disjoint": True})
        return
    if args.work_command == "verify-integration-base":
        from .review_base import verify_integration_base

        verify_integration_base(None, args.live_base, args.checked_head)
        print_json({"includes_live_base": True})
        return
    if args.work_command == "issue-snapshot":
        from .issue_snapshot import writer_issue_snapshot

        print_json(writer_issue_snapshot(args.repository, args.number))
        return
    if args.work_command == "kickoff":
        text = staged_kickoff(args.sha256)
        # Print the exact UTF-8 kickoff, whatever the console's code page.
        sys.stdout.flush()
        sys.stdout.buffer.write(text.encode("utf-8"))
        sys.stdout.buffer.flush()
        return
    if args.work_command == "publish" and args.show:
        from . import publication

        print_json(publication.show(lambda name: git_path(None, name)))
        return
    base_url, token = credential()
    api = guarded(APIClient(base_url, token).call, token)
    if args.work_command == "status":
        result = api("/v1/writer")
    elif args.work_command == "next":
        result = api("/v1/writer/attempt", method="POST")
    elif args.work_command == "stop-confirmed":
        current = api("/v1/writer")
        state = current["state"]
        if not state.get("stopping"):
            raise ValueError("No stop request is awaiting confirmation")
        route = (f"/v1/items/{quote_segment(current['item_id'])}"
                 f"/executions/{quote_segment(current['id'])}/stop-confirmed")
        result = api(route, body={"expected_version": current["version"], "stage": state["stage"],
                                  "attempt_id": current["writer"]["attempt_id"]},
                     key=f"{current['id']}-stop-{current['version']}")
    elif args.work_command == "capacity":
        current = api("/v1/writer")
        body = {"phase": args.phase, "expected_revision": current["writer"]["capacity_revision"]}
        if args.phase == "delivering" and current["writer"]["building"]:
            try:
                body["handoff_head"] = git_text(None, "rev-parse", "HEAD", error=ValueError).strip()
            except ValueError as error:
                raise ValueError("Cannot read the reviewed commit for the publication handoff") from error
        result = api("/v1/writer/capacity", body=body)
    elif args.work_command in {"review", "pre-merge", "request-merge"}:
        current = api("/v1/writer")
        payload = {"expected_version": current["version"], "pr_url": args.pr, "head": args.head}
        if args.work_command == "review":
            payload.update(reviewer_type=args.reviewer_type, reviewer_id=args.reviewer_id,
                           independent=args.independent, verdict=args.verdict, scope=args.scope, source=args.source)
        elif args.work_command == "pre-merge":
            payload.update(require_review=args.require_review, auto=args.auto)
        if args.work_command != "request-merge":
            result = api(f"/v1/writer/{args.work_command}", body=payload)
        if args.work_command != "review" and (issue := current.get("source_issue")) is not None:
            if args.work_command == "pre-merge" and args.auto:
                raise ValueError("Source-issue delivery requires a direct merge pinned to its head, not auto-merge")
            repository, number = issue["repository"], issue["number"]
            try:
                message = git_text(None, "--no-replace-objects", "show", "-s", "--format=%B", "--no-notes",
                                   args.head, "--", error=ValueError)
                snapshot = delivered_issue_snapshot(message, repository, number, error=ValueError)
            except ValueError as error:
                raise ValueError(f"Cannot verify source-issue trailers on {args.head}; "
                                 "ensure the exact PR head is available locally and Git can parse its message") from error
            if not snapshot:
                raise ValueError(f"PR head {args.head} must contain exactly one Phalanx-Full-Delivery: "
                                 f"{repository}#{number} and one Phalanx-Issue-Snapshot: <64-hex fingerprint>. "
                                 "Refresh the issue snapshot, fix the head commit trailers, and repeat exact-head checks.")
        if args.work_command == "request-merge":
            result = api("/v1/writer/merge-request", body=payload)
    elif args.work_command == "publish":
        from . import publication

        body = None if args.body_file is None else args.body_file.read_text(encoding="utf-8-sig")
        result = publication.request(api, lambda name: git_path(None, name), title=args.title, body=body)
    elif args.work_command == "progress":
        result = api("/v1/writer/progress", body={"note": args.note})
    elif args.work_command == "usage":
        from .usage_collection import active_snapshot, read_snapshot

        if args.file is not None:
            payload = read_snapshot(args.file)
        else:
            payload = active_snapshot(api, native_file=args.native)
        result = api("/v1/writer/usage", body=payload)
    elif args.work_command == "result":
        payload = json.loads(args.file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("The result file must hold a JSON object")
        result = post_result(api, args.attempt, payload, args.key)
    elif args.work_command == "wait":
        fields = (args.reason, args.actor, args.trigger)
        if (args.clear and any(field is not None for field in fields)) or (
            not args.clear and not all(field and field.strip() for field in fields)
        ):
            raise ValueError("Use --clear alone or provide --reason, --actor and --trigger")
        if args.clear and args.attempt:
            raise ValueError("Clearing a hold is attempt-free")
        wait = None if args.clear else {"reason": f"{args.actor.strip()}: {args.reason.strip()}",
                                        "trigger": args.trigger.strip()}
        result = post_result(api, args.attempt, {"outcome": "external_wait", "wait": wait}, version=args.version)
    elif args.work_command == "resume-rework":
        result = post_result(api, None, {
            "outcome": "question_obsolete", "decision_head": args.decision_head,
            "wait": {"reason": args.reason, "trigger": "The same writer obtains Building before code rework"},
        }, version=args.version)
    elif args.work_command == "check-failure":
        result = check_failure(api, args)
    else:
        question = {"prompt": args.prompt, "options": args.options, "handoff": args.handoff}
        if args.proposed_default:
            question["proposed_default"] = args.proposed_default
        payload = {"outcome": "needs_input", "question": question}
        if args.decision_head:
            payload["decision_head"] = args.decision_head
        result = post_result(api, args.attempt, payload, args.key)
    print_json(result)
