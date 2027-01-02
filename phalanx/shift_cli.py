"""Argument parsing and command dispatch for `phx shift`."""

from argparse import SUPPRESS, ArgumentParser
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from time import time

from . import claude_captain, claude_close, claude_code, claude_readiness, codex_threads, host_merge, publication, quota as quota_source, shift
from .api_client import APIClient, quote_segment as _q
from .api_client import repository_remotes
from .charter import ShiftError, delegated_intake, load_charter, load_config
from .client_check import client_check, client_mismatch
from .codex_rpc import endpoint as codex_endpoint
from .file_lock import wait_file_lock
from .flag_actions import STARTUP_PROMPT, escalate, review_flag
from .issue_scout_client import issue_imports
from .json_utils import print_json
from .maintenance import (
    DAILY_LIMIT, exact_reclaim, maintenance, maintenance_status, reconcile_maintenance,
)
from .muster import direct_config
from .session_links import captain_lookup_route, session_reference
from .shift_archive import archive_check, archive_result, archive_status, cleanup_handoff, owner_cleanup_digest, retirement_batch
from .worktree_inventory import (
    DEFAULT_RECLAIM_LIMIT, MAX_EXACT_TARGETS, MAX_RECLAIM_LIMIT, inventory, reclaim, scheduled_preview,
)


PROMPTS = ("captain", "keeper", "worker", "report-probe", "issue-delivery",
           "intake", "forwarding", "hygiene", "cleanup", "context",
           "wake", "copilot-usage-query", "flaky-tests", "hosted-ci-diagnostics")

# Writers normally record their first message within seconds of a terminal start.
STARTUP_SECONDS = 120


def _writer_route(args, suffix=""):
    return f"/v1/items/{_q(args.item)}/executions/{_q(args.execution)}/writer{suffix}"


def _hold_command(api, args):
    fields = (args.reason, args.actor, args.trigger)
    if (args.clear and any(field is not None for field in fields)) or (
        not args.clear and not all(field and field.strip() for field in fields)
    ):
        raise ShiftError("Use --clear alone or provide --reason, --actor and --trigger")
    wait = None if args.clear else {"reason": f"{args.actor.strip()}: {args.reason.strip()}",
                                    "trigger": args.trigger.strip()}
    return api(f"/v1/items/{_q(args.item)}/executions/{_q(args.execution)}/hold",
               body={"captain_id": args.captain, "expected_version": args.version, "wait": wait},
               key=f"{args.execution}-hold-{args.version}")


def _record_delivery_command(api, config, args):
    from .external_delivery import ExternalDeliveryError, record_external_delivery
    item = api(f"/v1/items/{_q(args.item)}")
    mapping = config.get("repositories", {}).get(item["repository_id"], {})
    try:
        return record_external_delivery(
            api, args.item, args.pr, args.reason, base_branch=mapping.get("base_branch"),
            execution_id=args.execution, version=args.version, repair=args.repair, captain_id=args.captain)
    except ExternalDeliveryError as error:
        raise ShiftError(str(error)) from error


def _retire_captain_body(args):
    body = {"captain_id": args.captain, "session_ref": args.session_ref, "runtime": args.runtime,
            "session_id": args.session_id, "expected_heartbeat_at": args.expected_heartbeat_at,
            "observed_at": args.observed_at or datetime.now(UTC).isoformat(),
            "outcome": args.outcome, "evidence": args.evidence}
    if args.native_last_activity_at is not None:
        body["native_last_activity_at"] = args.native_last_activity_at
    return body


def configure_shift_parser(shift):
    # --config is accepted before or after the action. The action's copy only overrides when given.
    shared = ArgumentParser(add_help=False)
    shared.add_argument("--config", type=Path, default=SUPPRESS, help="shift config JSON")
    shared.add_argument("--home", default=SUPPRESS, help="existing muster directory")
    shift.add_argument("--config", type=Path, default=os.environ.get("PHALANX_SHIFT_CONFIG"),
                       help="shift config JSON (default: PHALANX_SHIFT_CONFIG)")
    shift.add_argument("--home", help="existing muster directory (otherwise PHALANX_HOME or user locator)")
    actions = shift.add_subparsers(dest="shift_command", required=True)
    show = actions.add_parser("prompt", parents=[shared], help="print a canonical operating prompt")
    show.add_argument("name", choices=PROMPTS)
    actions.add_parser("charter", parents=[shared], help="validate the charter and show its revision")
    actions.add_parser("client-check", parents=[shared],
                       help="after a client adoption, verify work_command and the kickoff's commands run this client")
    wake_up = actions.add_parser("wake", parents=[shared],
                                 help="heartbeat, scout, and print current status and any due reinforcement")
    wake_up.add_argument("--captain", required=True)
    acknowledge = actions.add_parser("ack-reinforcement", parents=[shared],
                                      help="acknowledge the reinforcement interval actually read")
    acknowledge.add_argument("--captain", required=True)
    acknowledge.add_argument("--interval", required=True, type=int)
    begin = actions.add_parser("start", parents=[shared], help="register this chat as a Captain")
    begin.add_argument("--session-ref", required=True, help="this chat's native session ID or link")
    begin.add_argument("--parent", help="the Captain that launched this one")
    beat = actions.add_parser("heartbeat", parents=[shared], help="re-read the charter and heartbeat")
    beat.add_argument("--captain", required=True)
    beat.add_argument("--compaction-count", type=int,
                      help="native session's cumulative successful compactions; omit if unavailable")
    beat.add_argument("--state", choices=["active", "ending", "ended"])
    beat.add_argument("--focus", nargs="*", help="item IDs this wake acts on")
    beat.add_argument("--session", nargs=2, action="append", dest="sessions", metavar=("ID", "NAME"),
                      help="a visible Phalanx session; repeat for each")
    beat.add_argument("--session-writer", nargs=2, action="append", metavar=("ID", "NONCE"),
                      help="a reported session's full writer nonce, verified from its kickoff; repeat for each")
    beat.add_argument("--session-availability", nargs=2, action="append", metavar=("ID", "STATE"),
                      help="explicit native lookup result: present, missing or deleted; requires --session")
    beat.add_argument("--session-alias", nargs=2, action="append", metavar=("ID", "ALIAS"),
                      help="another ID the runtime's own session lookup resolved to the same session; "
                           "never a title or quoted ID; requires --session")
    beat.add_argument("--no-sessions", action="store_true", help="report that no such session is visible")
    beat.add_argument("--repository-blocked", nargs=2, action="append", metavar=("REPOSITORY", "REASON"),
                      help="record a native trust/readiness blocker until explicitly cleared")
    beat.add_argument("--repository-ready", action="append", metavar="REPOSITORY",
                      help="clear a runtime blocker after native verification")
    show_status = actions.add_parser("status", parents=[shared], help="flags, Captains and the charter's open items")
    show_status.add_argument("--captain", help="also read this Captain, including ended-writer cleanup")
    show_status.add_argument("--as-captain", help="attribute this call to your own Captain registration")
    current = actions.add_parser("current", parents=[shared],
                                 help="resolve a live active Captain by binding or global uniqueness")
    current.add_argument("--session-ref", help="exact provider-scoped reference verified in the native runtime")
    imports = actions.add_parser("issue-imports", parents=[shared],
                                 help="list earlier issue imports linked to an item filed for something else (read-only)")
    imports.add_argument("--needs-decision", action="store_true",
                         help="show only looks_skipped and unclear entries")
    intake = actions.add_parser("intake", parents=[shared],
                                help="admit runtime-verified owner-delegated work (also needs owner token)")
    intake.add_argument("--captain", required=True)
    intake.add_argument("--captain-session", help="this Captain's verified provider-scoped native reference")
    intake.add_argument("--source-session", required=True, help="actual runtime sender, not a quoted identity")
    intake.add_argument("--request-id", required=True, help="stable identity retained across identical retries")
    intake.add_argument("--file", type=Path, required=True, help="ordinary intake payload JSON")
    intake.add_argument("--existing-item", help="reuse verified matching previously admitted work; never rerun it")
    act = actions.add_parser("action", parents=[shared], help="record an action on the item's timeline")
    act.add_argument("--captain", required=True)
    act.add_argument("--item", required=True)
    act.add_argument("--action", required=True, help="what you did, for example `launched` or `replaced`")
    act.add_argument("--reason", required=True)
    hold = actions.add_parser("hold", parents=[shared],
                              help="record or clear an owner-directed hold on attempt-free work before delivery")
    hold.add_argument("--captain", required=True)
    hold.add_argument("--item", required=True)
    hold.add_argument("--execution", required=True)
    hold.add_argument("--version", type=int, required=True, help="inspected execution version")
    hold.add_argument("--reason")
    hold.add_argument("--actor", help="role responsible for the next action")
    hold.add_argument("--trigger", help="observable event that resumes the work")
    hold.add_argument("--clear", action="store_true", help="requeue the held work at its stage")
    delivered = actions.add_parser(
        "record-delivery", parents=[shared],
        help="record checked_in for an item whose PR was verified merged outside a Phalanx writer")
    delivered.add_argument("--captain", required=True)
    delivered.add_argument("--item", required=True)
    delivered.add_argument("--pr", required=True, help="the merged PR's GitHub URL")
    delivered.add_argument("--reason", required=True, help="who delivered it and why no writer did")
    delivered.add_argument("--execution", help="pin to this inspected execution ID; requires --version")
    delivered.add_argument("--version", type=int, help="pin to this inspected execution version")
    delivered.add_argument("--repair", action="store_true",
                           help="repair a cancelled execution whose merge is verified")
    escalated = actions.add_parser(
        "escalate", parents=[shared],
        help="put a problem only the owner can settle in their Needs you list, or --clear it")
    escalated.add_argument("--captain", required=True)
    escalated.add_argument("--item", required=True)
    escalated.add_argument("--execution", required=True)
    escalated.add_argument("--reason", help="what is wrong and why no Captain, writer or retry can fix it")
    escalated.add_argument("--action", help="exactly what the owner needs to do")
    escalated.add_argument("--clear", action="store_true")
    review = actions.add_parser(
        "review-flag", parents=[shared],
        help="record the outcome of reviewing a past merge flag; removes the open flag and keeps the record")
    review.add_argument("--captain", required=True)
    review.add_argument("--item", required=True)
    review.add_argument("--execution", required=True)
    review.add_argument("--kind", required=True, help="the flag's kind, for example merge_outside_check_in_target")
    review.add_argument("--outcome", required=True, help="what you verified and concluded")
    end = actions.add_parser("handoff", parents=[shared],
                             help="save the handoff, get the successor's name and kickoff, and end once it is ready")
    end.add_argument("--captain", required=True)
    end.add_argument("--note", required=True, help="what your successor needs to know")
    retire = actions.add_parser("retire-reconciler", parents=[shared],
                                help="forget a decommissioned reconciler's heartbeat")
    retire.add_argument("runner_id")
    stale = actions.add_parser(
        "retire-captain", parents=[shared],
        help="end another stale, non-live Captain registration on native-loss evidence; take its writers and intents")
    stale.add_argument("--captain", required=True, help="your own live, active Captain registration")
    stale.add_argument("--stale", required=True, help="the stale Captain registration to retire")
    stale.add_argument("--session-ref", required=True, help="its exact recorded session_ref")
    stale.add_argument("--expected-heartbeat-at", required=True, help="its exact recorded heartbeat_at")
    stale.add_argument("--runtime", required=True, help="native runtime of the exact session looked up")
    stale.add_argument("--session-id", required=True, help="exact native session ID looked up")
    stale.add_argument("--outcome", required=True, choices=["archived", "deleted", "not_found", "inactive"],
                       help="authoritative exact native lookup result")
    stale.add_argument("--native-last-activity-at",
                       help="inactive only: the native session's last recorded activity (ISO 8601)")
    stale.add_argument("--observed-at", help="when the native lookup ran (default: now); at most five minutes old")
    stale.add_argument("--evidence", required=True, help="what the exact native lookup showed")
    lookup = actions.add_parser("archive-status", parents=[shared],
                                help="inspect exact session bindings and receipt without retrying cleanup")
    lookup.add_argument("--session", required=True)
    lookup.add_argument("--by", required=True, help="reporting native session ID")
    batch = actions.add_parser("retirement-batch", parents=[shared],
                               help="select a bounded cleanup batch; never invoke the runtime")
    batch.add_argument("--captain", required=True)
    batch.add_argument("--by", required=True, help="the retiring Captain's native session ID")
    batch.add_argument("--inventory", required=True, type=Path, help="verified native writer inventory JSON")
    inherited = actions.add_parser("cleanup-handoff", parents=[shared],
                                   help="read predecessor cleanup and native-authority blockers without transferring control")
    inherited.add_argument("--captain", required=True)
    check = actions.add_parser("archive-check", parents=[shared],
                               help="check local work before using runtime session tools to archive")
    check.add_argument("--session", required=True)
    check.add_argument("--by", required=True, help="reporting native session ID")
    check.add_argument("--read-only", action="store_true", help="check with local Git objects without locking or fetching")
    location = check.add_mutually_exclusive_group()
    location.add_argument("--item")
    location.add_argument("--worktree", type=Path)
    location.add_argument("--no-worktree", action="store_true")
    location.add_argument("--native-archived", metavar="EVIDENCE",
                          help="reconcile an exact session already archived natively; do not run Git")
    digest = actions.add_parser("owner-cleanup-digest", parents=[shared],
                                help="group owner-only refusals and reconcile verified native archives")
    digest.add_argument("--by", required=True, help="reporting native session ID")
    digest.add_argument("--inventory", required=True, type=Path, help="fresh exact native cleanup inventory JSON")
    digest.add_argument("--previous-revision", help="revision of the last digest actually surfaced to the owner")
    actions.add_parser("worktree-inventory", parents=[shared],
                       help="report direct worktree storage and lifecycle evidence without removing anything")
    reclaim_worktrees = actions.add_parser("worktree-reclaim", parents=[shared],
                                           help="preview finished direct worktrees, or remove exact named targets")
    reclaim_worktrees.add_argument("--apply", action="store_true",
                                   help="remove only the --target pairs named here, behind the removal fence "
                                        "(default: preview only)")
    reclaim_worktrees.add_argument("--limit", type=int, default=DEFAULT_RECLAIM_LIMIT,
                                   choices=range(1, MAX_RECLAIM_LIMIT + 1), metavar="N",
                                   help=f"maximum preview candidates (default {DEFAULT_RECLAIM_LIMIT}, max {MAX_RECLAIM_LIMIT})")
    reclaim_worktrees.add_argument("--target", nargs=2, action="append", metavar=("PATH", "HEAD"),
                                   help=f"exact resolved worktree path and its full HEAD commit (apply only; "
                                        f"repeat up to {MAX_EXACT_TARGETS} times)")
    reclaim_worktrees.add_argument("--authorization",
                                   help="operator authorization for these exact targets, recorded in the receipt")
    actions.add_parser("maintenance", parents=[shared],
                       help="run one due local worktree and resource preview batch; never removes")
    reconcile = actions.add_parser("maintenance-reconcile", parents=[shared],
                                   help="record operator verification of an interrupted apply; never remove paths")
    reconcile.add_argument("--started-at", required=True, help="exact timestamp of the interrupted batch")
    reconcile.add_argument("--evidence", required=True, help="sanitized verification of every exact target and registration")
    archived = actions.add_parser("archive-result", parents=[shared],
                                  help="record a runtime archive result, without invoking the runtime")
    archived.add_argument("--session", required=True)
    archived.add_argument("--by", required=True, help="reporting native session ID")
    archived.add_argument("--outcome", required=True, choices=["archived", "refused", "blocked"])
    archived.add_argument("--reason", required=True)
    start_writer = actions.add_parser("launch", parents=[shared],
                                      help="prepare an item's worktree and register its writer intent")
    start_writer.add_argument("--captain", required=True)
    selection = start_writer.add_mutually_exclusive_group(required=True)
    selection.add_argument("--item")
    selection.add_argument("--fill", action="store_true",
                           help="reserve eligible items up to both capacity limits in one batch")
    start_writer.add_argument("--independent-final-head-review", action="store_true",
                              help="project the current charter's required independent NON-AUTHOR exact-head review")
    start_writer.add_argument("--charter-revision",
                              help="pin the validated charter used to project review requirements")
    start_writer.add_argument("--replaces", metavar="WRITER",
                              help="replace this open writer, attesting that its session is stopped")
    for name, help_text in (("writer", "confirm a launched session or report its state"),
                            ("withdraw", "end a writer whose session is stopped or never launched")):
        action = actions.add_parser(name, parents=[shared], help=help_text)
        for option in ("--captain", "--item", "--execution", "--writer"):
            action.add_argument(option, required=True)
    publish = actions.add_parser("publish", parents=[shared],
                                 help="publish a sandboxed writer's pending request with this host's GitHub access")
    publish.add_argument("--captain", required=True)
    publish.add_argument("--item", required=True)
    merge = actions.add_parser("merge", parents=[shared],
                               help="merge a sandboxed writer's requested PR head, once the owner allowed it")
    merge.add_argument("--captain", required=True)
    merge.add_argument("--item", required=True)
    codex = actions.add_parser("codex-thread", parents=[shared],
                               help="open or recover a launch's Codex thread at its worktree and confirm the writer")
    codex.add_argument("--captain", required=True)
    codex.add_argument("--launch", type=Path, required=True, help="the saved `shift launch` result JSON")
    codex.add_argument("--resume-after", metavar="TURN_ID",
                       help="report a verified native execution failure and resume the confirmed thread after this turn")
    actions.add_parser("codex-readiness", parents=[shared], help="inspect the Codex launch endpoint and sandbox")
    captain_thread = actions.add_parser("codex-captain", parents=[shared],
                                        help="open or recover a Codex Captain thread")
    captain_thread.add_argument("--cwd", type=Path, required=True, help="absolute Captain workspace path")
    source = captain_thread.add_mutually_exclusive_group(required=True)
    source.add_argument("--keeper", action="store_true", help="start a Captain from the keeper")
    source.add_argument("--handoff", type=Path, help="saved `shift handoff` result JSON")
    captain_thread.add_argument("--parent", help="most recent Captain ID for a keeper launch")
    rename = actions.add_parser("codex-rename", parents=[shared], help="rename an exact Codex thread")
    rename.add_argument("--session", required=True)
    rename.add_argument("--name", required=True)
    actions.add_parser("claude-readiness", parents=[shared],
                       help="check Claude Code launch prerequisites without changing anything")
    claude_captain_parser = actions.add_parser(
        "claude-captain", parents=[shared],
        help="set up, start, find, resume, succeed or keep this host's visible Claude Code Captain")
    claude_captain_parser.add_argument("--from", dest="source", type=Path, metavar="CONFIG",
                                       help="existing Captain config to derive a missing --config from")
    claude_captain_parser.add_argument("--cwd", type=Path,
                                       help="Captain directory for a first start (default: this directory)")
    claude_captain_parser.add_argument("--open-trust", action="store_true",
                                       help="also open Claude Code at each checkout that still needs the owner's "
                                            "folder trust answer")
    again = claude_captain_parser.add_mutually_exclusive_group()
    again.add_argument("--resume", action="store_true", help="reopen the same session after its terminal closed")
    again.add_argument("--restart", action="store_true",
                       help="repeat a pending start or resume after verifying no terminal or app session for it is open")
    again.add_argument("--keeper", action="store_true",
                       help="one scheduled pass: recover the Captain only if its session provably stopped")
    claude_captain_parser.add_argument("--app-recovery-refused", nargs=2, metavar=("CAPTAIN", "HEARTBEAT"),
                                       help="with --keeper: report the native app's refused recovery for this wake")
    again.add_argument("--refused", metavar="REASON",
                       help="with --handoff: the desktop app refused start_session with this text and started nothing")
    claude_captain_parser.add_argument("--handoff", type=Path, metavar="FILE",
                                       help="start or check the successor for this saved `shift handoff` result; "
                                            "rerun until it reports ready")
    claude = actions.add_parser("claude-writer", parents=[shared],
                                help="start or recover a launch's Claude Code session at its worktree and "
                                     "confirm the writer")
    claude.add_argument("--captain", required=True)
    claude.add_argument("--launch", type=Path, required=True, help="the saved `shift launch` result JSON")
    outcome = claude.add_mutually_exclusive_group()
    outcome.add_argument("--restart", action="store_true",
                         help="start again after verifying the earlier start never ran the session")
    outcome.add_argument("--refused", metavar="REASON",
                         help="the desktop app refused start_session with this text and started nothing")
    claude.add_argument("--app-session", help="the local_<UUID> ID the desktop app returned for this writer")
    claude.add_argument("--app-link", help="the link list_sessions returned for that app session")
    claude_sessions = actions.add_parser("claude-sessions", parents=[shared],
                                         help="list Claude Code sessions recorded at item worktrees or --cwd")
    claude_sessions.add_argument("--cwd", type=Path, action="append",
                                 help="a working directory to inspect instead of every item worktree; repeat")
    close = actions.add_parser("claude-close", parents=[shared],
                               help="close this host's Claude Code sessions of completed writers; every wake does this too")
    close.add_argument("--captain", required=True, help="a live or ended Captain; its ended predecessors are included")
    writer = actions.choices["writer"]
    writer.add_argument("--session-id", help="the launched native session's ID (confirms the launch)")
    writer.add_argument("--session-url")
    writer.add_argument("--state", choices=["busy", "idle", "stopped", "error"])
    writer.add_argument("--abandon", action="store_true",
                        help="hand this unconfirmed intent to any live Captain")
    withdraw = actions.choices["withdraw"]
    withdraw.add_argument("--reason", required=True)
    withdraw.add_argument("--stopped", action="store_true", help="attest that the session is stopped")
    withdraw.add_argument("--exhaustion-signal",
                          help="the provider's verbatim quota or rate-limit code; requeues the attempt and pauses "
                               "the writer's runtime/account (requires --stopped and --exhaustion-evidence)")
    withdraw.add_argument("--exhaustion-evidence", help="the provider's error message for --exhaustion-signal")
    withdraw.add_argument("--resume-at", help="the provider's RFC3339 reset time, when reported")
    usage = actions.add_parser("usage", parents=[shared],
                               help="observe a bound writer's usage, including after delivery")
    for option in ("--captain", "--item", "--execution", "--writer"):
        usage.add_argument(option, required=True)
    from .usage_collection import add_usage_arguments

    add_usage_arguments(usage, allow_unavailable=True)
    usage.add_argument("--reconcile-unavailable", action="store_true",
                       help="supersede a final unavailable record with a verified Copilot --native row")
    quota = actions.add_parser("quota", parents=[shared],
                               help="report this Captain's provider quota from a verified source, or that none exists")
    quota.add_argument("--captain", required=True)
    source = quota.add_mutually_exclusive_group(required=True)
    source.add_argument("--codex-app-server", action="store_true",
                        help="read account/rateLimits/read through the local codex app-server")
    source.add_argument("--codex-rate-limits", type=Path, metavar="FILE",
                        help="a recorded Codex account/rateLimits/read result JSON")
    source.add_argument("--copilot-quota", type=Path, metavar="FILE",
                        help="a recorded Copilot SDK account.getQuota result JSON")
    source.add_argument("--unavailable", metavar="REASON",
                        help="report that this runtime exposes no supported quota source")


def _heartbeat_command(api, config, charter, args):
    if args.no_sessions and (args.sessions or args.session_writer or args.session_availability
                             or args.session_alias):
        raise ShiftError("Pass --session or --no-sessions, not both")
    sessions = [] if args.no_sessions else args.sessions and [
        {"id": session_id, "name": name, "runtime": config["runtime"]} for session_id, name in args.sessions]
    by_id = {session["id"]: session for session in sessions or []}
    for session_id, nonce in args.session_writer or []:
        if session_id not in by_id:
            raise ShiftError("--session-writer requires a matching --session")
        by_id[session_id]["writer_nonce"] = nonce
    for session_id, availability in args.session_availability or []:
        if session_id not in by_id or availability not in ("present", "missing", "deleted"):
            raise ShiftError("--session-availability requires a matching --session and present, missing or deleted")
        by_id[session_id]["availability"] = availability
    for session_id, alias in args.session_alias or []:
        if session_id not in by_id or alias == session_id:
            raise ShiftError("--session-alias requires a matching --session and a different alias")
        by_id[session_id].setdefault("aliases", []).append(alias)
    return shift.heartbeat(api, charter, args.captain, state=args.state,
                     focus=args.focus, sessions=sessions,
                     compaction_count=args.compaction_count, config=config,
                     repository_blocks=args.repository_blocked or (),
                     repository_ready=args.repository_ready or ())


def _usage_command(api, args, config=None):
    from .usage_collection import finished_snapshot, read_snapshot

    reconcile = getattr(args, "reconcile_unavailable", False)
    if reconcile and not args.native:
        raise ValueError("--reconcile-unavailable requires --native ROW.json")
    if args.file is not None:
        snapshot = read_snapshot(args.file)
    else:
        snapshot = finished_snapshot(api, item=args.item, execution=args.execution, writer=args.writer,
                                     config=config, native_file=args.native, unavailable=args.unavailable,
                                     reconcile_unavailable=reconcile)
        if snapshot is None:
            return {"accepted": False, "reason": "Completed writer usage is already observed"}
    route = (f"/v1/items/{_q(args.item)}/executions/{_q(args.execution)}"
             f"/writers/{_q(args.writer)}/usage")
    body = {"captain_id": args.captain, "snapshot": snapshot}
    if reconcile:
        body["reconcile_unavailable"] = True
    return api(route, body=body)


def _withdraw_command(api, args):
    body = {"captain_id": args.captain, "writer_id": args.writer, "reason": args.reason, "stopped": args.stopped}
    exhaustion = {key: value for key, value in (
        ("signal", args.exhaustion_signal), ("evidence", args.exhaustion_evidence), ("resume_at", args.resume_at)
    ) if value is not None}
    if exhaustion:
        if not args.stopped:
            raise ShiftError("Exhaustion needs --stopped")
        body["exhaustion"] = exhaustion
    return api(_writer_route(args, "/withdraw"), body=body)


def _quota_command(api, config, args):
    if args.codex_app_server:
        snapshot = quota_source.collect_codex(command=config.get("codex_app_server"))
    elif args.codex_rate_limits or args.copilot_quota:
        path = args.codex_rate_limits or args.copilot_quota
        # A saved result was observed when it was written, not when it is reported.
        observed_at = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        normalize = quota_source.codex_rate_limits if args.codex_rate_limits else quota_source.copilot_account_quota
        snapshot = normalize(json.loads(path.read_text(encoding="utf-8-sig")), observed_at=observed_at)
    else:
        snapshot = quota_source.unavailable(quota_source.provider_for(config["runtime"]), args.unavailable)
    return api(f"/v1/captains/{_q(args.captain)}/quota", body=snapshot, method="PUT")


def _writer_command(api, args):
    body = {"captain_id": args.captain, "writer_id": args.writer}
    values = (("session_id", args.session_id), ("session_url", args.session_url), ("state", args.state))
    body.update({field: value for field, value in values if value is not None})
    if args.abandon:
        body["abandon"] = True
    return api(_writer_route(args), body=body, method="PATCH")


def _codex_endpoint(config):
    if config["runtime"] != "codex":
        raise ShiftError("This command needs a shift config whose runtime is codex")
    return codex_endpoint(config)


def _read_launch(path):
    launch = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(launch, dict) or not isinstance(launch.get("writer"), dict):
        raise ShiftError("The launch file must hold one `shift launch` result")
    return launch


def _confirm_writer(api, captain, launch, session_id, session_url=None):
    route = f"/v1/items/{_q(launch['item_id'])}/executions/{_q(launch['execution_id'])}/writer"
    confirmed = api(route, method="PATCH", body={
        "captain_id": captain, "writer_id": launch["writer"]["id"], "session_id": session_id,
        **({"session_url": session_url} if session_url else {})})
    return confirmed.get("writer", confirmed)


def _codex_thread_command(api, config, args):
    endpoint = _codex_endpoint(config)
    launch = _read_launch(args.launch)
    failed_turn = getattr(args, "resume_after", None)
    if failed_turn is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", failed_turn):
        raise ShiftError("Supply the native failed turn ID to --resume-after")
    item = _q(launch["item_id"])
    credential = shift.credential_path(launch["worktree"])
    with wait_file_lock(credential.with_name(shift.LAUNCH_LOCK), error=ShiftError, timeout=shift.LAUNCH_LOCK_SECONDS):
        observed = api(f"/v1/operator/items/{item}")["item"]
        writer = observed.get("writer") or {}
        bound = writer.get("session_id")
        nonce = launch.get("session_identity", {}).get("writer_nonce")
        if (observed["id"] != launch["execution_id"]
                or writer.get("id") != launch["writer"]["id"] or writer.get("state") == "ended"
                or (not bound and writer.get("captain_id") != args.captain) or writer.get("runtime") != "codex"
                or not nonce or writer.get("nonce") != nonce or shift._read_credential(credential).get("nonce") != nonce):
            raise ShiftError("Launch no longer matches this Captain's active Codex writer and full nonce")
        if failed_turn is not None and not bound:
            raise ShiftError("--resume-after requires a confirmed Codex thread")

        if failed_turn is not None:
            _codex_recovery_action(api, item, args.captain, writer["id"], failed_turn, recovered=False)
        ready = codex_threads.readiness(**endpoint)
        if ready["blocker"]:
            raise ShiftError(ready["blocker"])
        execution = api(f"/v1/items/{item}")["execution"]
        if execution["id"] != launch["execution_id"] or execution["state"].get("stopping"):
            raise ShiftError("The launch execution changed or is stopping; reconcile it before resuming Codex")
        thread = codex_threads.open_worker_thread(launch, **endpoint, bound_session=bound, failed_turn=failed_turn)
        if failed_turn is not None:
            _codex_recovery_action(api, item, args.captain, writer["id"], failed_turn, recovered=True)
        return {"thread": thread, "runtime_readiness": ready,
                "writer": writer if bound else _confirm_writer(api, args.captain, launch, thread["session_id"])}


def _codex_recovery_action(api, item, captain, writer_id, turn, *, recovered):
    action = "runtime_recovered" if recovered else "runtime_failed"
    reason = ("Resumed the confirmed Codex writer after native readiness recovered." if recovered else
              "Native execution failed in the confirmed Codex thread. Restore Codex readiness and retry the "
              "same thread with codex-thread --resume-after; the writer and worktree are retained.")
    key = sha256(f"{captain}:{writer_id}:{turn}:{action}".encode()).hexdigest()
    api(f"/v1/items/{item}/captain-actions", key=key,
        body={"captain_id": captain, "action": action, "reason": reason})


def _refused_app_start(api, captain, launch, reason):
    """Release a reservation the app refused to start and show its item as waiting."""
    route = f"/v1/items/{_q(launch['item_id'])}"
    api(f"{route}/executions/{_q(launch['execution_id'])}/writer/withdraw", body={
        "captain_id": captain, "writer_id": launch["writer"]["id"],
        "reason": f"never launched: the Claude desktop app refused the session start: {reason}"})
    api(f"{route}/captain-actions", body={
        "captain_id": captain, "action": "held",
        "reason": f"Waiting for the owner to message this Captain in the Claude desktop app, which refused an "
                  f"unattended session start: {reason}"})
    return {"status": "waiting", "reason": reason,
            "next": "Never retry on a turn the owner did not begin. On the owner's next message here, record "
                    "`shift action --action released` for this item and launch it again. For unattended "
                    "starts the owner can set claude_code_launch to app-or-terminal."}


def _startup_flag(api, launch, **problem):
    """Tell the owner once that this writer waits at a startup question, or clear that without a problem."""
    key = {"kind": STARTUP_PROMPT, "item_id": launch["item_id"], "execution_id": launch["execution_id"]}
    if problem:
        api("/v1/flags", method="PUT", body={**key, **problem, "notify_owner": True})
    else:
        api("/v1/flags/clear", body=key)


def _overdue_start(api, launch, plan, staged):
    """Explain a terminal start that has recorded nothing for too long. Never answers or closes anything."""
    requested = staged.stat().st_mtime
    if time() - requested < STARTUP_SECONDS:
        return {}
    try:
        pid = claude_close.client_process(plan["session_id"])
    except ShiftError as error:
        return {"reason": f"The writer has not started, and its process could not be checked: {error}"}
    if pid is None:
        _startup_flag(api, launch)
        return {"reason": "The writer has not started and no process for its session is running, so it closed or never "
                          "opened. Check any window left open at cwd for an error before using --restart."}
    opened = datetime.fromtimestamp(requested, UTC).strftime("%Y-%m-%d %H:%M UTC")
    reason = ("Claude Code is open but has not started its work. It is probably waiting at a startup question "
              "in its window.")
    window = (f"the Claude Code terminal window for {launch.get('session_name') or launch['item_id']}, "
              f"requested {opened} in {plan['worktree']} (process {pid})")
    _startup_flag(api, launch, reason=reason, recovery=f"Answer the question in {window}.")
    return {"reason": reason, "window": window,
            "next": "The owner was told in Needs you which window to answer. Never answer it or use --restart while "
                    "it is open. Rerun on each wake until the writer is confirmed."}


def _claude_writer_command(api, config, args):
    _require_claude_code(config)
    mode = config.get("claude_code_launch", "terminal")
    in_app = mode in claude_code.APP_LAUNCH
    if not in_app and (args.refused is not None or args.app_session or args.app_link):
        raise ShiftError("The app options need a shift config whose claude_code_launch uses the app")
    if args.refused is not None and not args.refused.strip():
        raise ShiftError("--refused needs the app's exact refusal")
    link = claude_code.app_link(args.app_session, args.app_link)
    launch = _read_launch(args.launch)
    plan = claude_code.writer_launch(launch, command=config.get("claude_code"), mode=mode)
    session_id, worktree = plan["session_id"], plan["worktree"]
    if plan["unclear"]:
        return {"status": "pending", "cwd": worktree, "reason": plan["unclear"]}
    if plan["session"] is not None:
        if args.app_session and plan["in_terminal"]:
            raise ShiftError(f"Writer session {session_id} runs in a terminal, so it is not app session "
                             f"{args.app_session}; inspect both before confirming")
        result = {"status": "confirmed", "session_id": session_id,
                  "writer": _confirm_writer(api, args.captain, launch, session_id, link)}
        _startup_flag(api, launch)
        if args.app_session:
            result["app_session_id"] = args.app_session
        return result
    staged = claude_code.kickoff_path(worktree)
    marked = claude_code.carries(staged, plan["nonce"])
    fallback = staged.with_name(claude_code.FALLBACK_FILE)
    if args.refused is not None:
        if not marked:
            raise ShiftError("This launch has no requested app start to refuse; run the command without --refused")
        if claude_code.carries(fallback, plan["nonce"]):
            return {"status": "pending", "session_id": session_id, "cwd": worktree,
                    "reason": "The terminal fallback was already started. Rerun without --refused once that "
                              "terminal records its first message.",
                    **_overdue_start(api, launch, plan, staged)}
    elif in_app:
        if (marked or args.app_session) and not args.restart:
            reason = ("A start was already requested or reported, and no transcript at cwd carries this writer nonce yet. Look "
                      "for a session at cwd in list_sessions, including archived ones, and in any fallback "
                      "terminal. If one exists, open it and rerun this command. Use --restart only after "
                      "verifying that none exists and no start_session call is in flight.")
            in_fallback = marked and claude_code.carries(fallback, plan["nonce"])
            return {"status": "pending", "cwd": worktree, "reason": reason,
                    **(_overdue_start(api, launch, plan, staged) if in_fallback else {})}
        claude_code.stage_kickoff(worktree, launch["kickoff"])
        fallback.unlink(missing_ok=True)
        return {"status": "not_started", "cwd": worktree, "start_session": plan["start_session"],
                "next": "Call the app's start_session once with exactly these arguments, then rerun with "
                        "--app-session and --app-link. If the app refuses, rerun with --refused and its exact "
                        "text. If the outcome is unknown, rerun without options."}
    if mode == "app":
        result = _refused_app_start(api, args.captain, launch, args.refused.strip())
        staged.unlink(missing_ok=True)
        return result
    if mode == "background":
        return _start_background_writer(launch, plan, staged, marked and not args.restart)
    # Terminal mode, or the owner's configured fallback after the app refused.
    if marked and not args.restart and args.refused is None:
        return {"status": "pending", "session_id": session_id, "cwd": worktree, "argv": plan["argv"],
                "next": "The kickoff was already staged for a start. Rerun once the visible session "
                        "records its first message; use --restart only after verifying it never ran.",
                **_overdue_start(api, launch, plan, staged)}
    _startup_flag(api, launch)  # An earlier start's window no longer matters.
    staged = claude_code.stage_kickoff(worktree, launch["kickoff"])
    if args.refused is not None:
        fallback.write_text(plan["nonce"], encoding="utf-8")
    try:
        started = claude_code.start(plan["argv"], worktree, config.get("claude_code_terminal"))
    except ShiftError:
        # Nothing started, so a rerun may start it without --restart.
        if args.refused is None:
            staged.unlink()
        fallback.unlink(missing_ok=True)
        raise
    return {"status": "starting" if started else "not_started", "session_id": session_id, "cwd": worktree,
            "argv": plan["argv"],
            "next": ("Rerun once the visible session records its first message" if started else
                     "Start argv unchanged in a new visible terminal at cwd, then rerun")}


def _start_background_writer(launch, plan, staged, requested):
    worktree = plan["worktree"]
    if requested:
        return {"status": "pending", "cwd": worktree,
                "next": "A start was already requested. Rerun once its transcript records the first message. Use "
                        "--restart only after `claude agents --json --all` and `shift claude-sessions` show no "
                        "session at cwd, and no terminal or app session from an earlier launch mode is open there."}
    claude_code.stage_kickoff(worktree, launch["kickoff"])
    try:
        background = claude_code.start_background(plan["argv"], worktree)
    except ShiftError:
        staged.unlink()  # Nothing started, so a rerun may start it without --restart.
        raise
    if background is None:
        return {"status": "pending", "cwd": worktree,
                "next": "Claude Code did not confirm the start, so a session may exist. Rerun without --restart."}
    return {"status": "starting", "cwd": worktree, "background_id": background,
            "next": "Rerun once the session records its first message. The owner can open it with "
                    f"`claude attach {background}` or from `claude agents`."}


def _claude_close_command(api, config, charter, args):
    _require_claude_code(config)
    return claude_close.close_finished(api, config, charter, args.captain)


def _wake_command(api, config, charter, captain_id):
    result = shift.wake(api, charter, captain_id, config=config)
    if "handoff_trial" in result:
        return result
    return {**result, "maintenance": maintenance_status(config),
            **_close_finished_writers(api, config, charter, captain_id)}


def _close_finished_writers(api, config, charter, captain_id):
    """Close completed Claude Code writers on a wake. A failure is shown without hiding the wake's status."""
    if config.get("runtime") != claude_code.RUNTIME or config.get("workspace_read_only"):
        return {}
    try:
        return {"finished_writers": claude_close.close_finished(api, config, charter, captain_id)}
    except (ValueError, RuntimeError, OSError) as error:
        return {"finished_writers": {"error": f"Finished writer sessions were not checked: {error}"}}


def _claude_captain_config(args):
    """Create a missing Claude Code config from --from; an existing one is used unchanged."""
    if args.config is None or args.home is not None:
        raise ShiftError("Pass --config with the Claude Code Captain's own shift config path")
    if args.config.exists():
        return {"path": str(args.config.resolve()), "created": False}
    if args.source is None:
        raise ShiftError(f"{args.config} does not exist; pass --from with an existing Captain config to derive it")
    dropped = claude_captain.create_config(args.config, args.source)
    return {"path": str(args.config.resolve()), "created": True, "dropped": dropped}


def _claude_captain_command(api, config, args, setup, charter):
    _require_claude_code(config)
    app = config.get("claude_code_launch") == "app"
    if args.app_recovery_refused and not (args.keeper and app):
        raise ShiftError("--app-recovery-refused needs --keeper and claude_code_launch app")
    if args.open_trust and app:
        raise ShiftError("Open folder trust prompts in Claude Desktop when claude_code_launch is app")
    if args.handoff and (args.resume or args.keeper):
        raise ShiftError("--handoff starts or checks a successor; run --resume or --keeper without it")
    if args.refused is not None and (not args.refused.strip() or not args.handoff
                                     or config.get("claude_code_launch") not in claude_code.APP_LAUNCH):
        raise ShiftError("--refused needs the app's exact text, --handoff and a claude_code_launch that uses the app")
    handoff = _read_handoff(args.handoff) if args.handoff else None
    readiness = claude_readiness.readiness(config)
    result = {"config": setup, "runtime_readiness": readiness,
              "missing_trust": claude_captain.missing_trust(config, readiness)}
    if args.open_trust:
        result["opened_trust_prompts"] = claude_captain.open_trust_prompts(config, readiness)
        if result["missing_trust"] and not config.get("claude_code_terminal"):
            result["trust_next"] = "Without claude_code_terminal, run `claude` in each missing_trust checkout"
    if readiness["blocker"] and not (args.keeper and app):
        return {**result, "captain": {"status": "blocked", "next": readiness["blocker"]}}
    return {**result, "captain": claude_captain.open_captain(
        api, config, args.config, _shift_command(config, args.config, None),
        cwd=args.cwd, resume=args.resume, restart=args.restart, keeper=args.keeper, handoff=handoff,
        refused=args.refused, charter_revision=charter["revision"], app_refused=args.app_recovery_refused)}


def _require_claude_code(config):
    if config["runtime"] != claude_code.RUNTIME:
        raise ShiftError("This command needs a shift config whose runtime is claude-code")


def _shift_command(config, config_path, home):
    option = f'--home "{home}"' if home is not None else f'--config "{Path(config_path).resolve()}"'
    return config.get("shift_command") or f"python -m phalanx shift {option}"


def _read_handoff(path):
    """Return one saved `shift handoff` result that names its predecessor Captain."""
    handoff = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(handoff, dict) or not isinstance(handoff.get("captain"), dict):
        raise ShiftError("The handoff file must hold one `shift handoff` result")
    if not handoff["captain"].get("id"):
        raise ShiftError("The handoff does not identify a predecessor Captain")
    for key in ("kickoff", "session_name"):
        if not isinstance(handoff.get(key), str) or not handoff[key].strip():
            raise ShiftError(f"The handoff has no {key}")
    return handoff


def _codex_captain_command(config, args, home=None):
    endpoint = _codex_endpoint(config)
    if args.handoff:
        if args.parent:
            raise ShiftError("--parent applies only to a keeper launch")
        handoff = _read_handoff(args.handoff)
        if handoff.get("successors") != []:
            raise ShiftError("Reconcile the registered successors before launching a Captain")
        parent, kickoff, name = handoff["captain"]["id"], handoff["kickoff"], handoff["session_name"]
    else:
        parent, name = args.parent, "phx captain keeper"
        shift_command = _shift_command(config, args.config, home)
        start = "phx shift start --session-ref <your native session ID>"
        if parent:
            start += f" --parent {parent}"
        kickoff = (f"In this chat, `phx shift` means `{shift_command}`. "
                   f"Run `phx shift prompt captain` and follow First wake; register with `{start}`.")
    return codex_threads.open_captain_thread(args.cwd, kickoff, name, parent,
                                           config_path=args.config, **endpoint)


def _codex_rename_command(config, args):
    codex_threads.rename_thread(args.session, args.name, **_codex_endpoint(config))
    return {"session_id": args.session, "name": args.name}


def run_shift(args):
    if args.shift_command == "worktree-reclaim":
        if args.apply and not (args.target and (args.authorization or "").strip()):
            raise ShiftError("--apply requires one or more --target PATH HEAD pairs and --authorization")
        if not args.apply and (args.target or args.authorization):
            raise ShiftError("--target and --authorization are accepted only with --apply")
    if args.shift_command == "launch" and args.fill and args.replaces:
        raise ShiftError("--fill cannot replace writers; recover each existing writer explicitly")
    if args.shift_command == "prompt":
        print(shift.prompt(args.name))
        return
    home = setup = None
    if args.shift_command == "claude-captain":
        setup = _claude_captain_config(args)
    elif args.config is None or args.home is not None:
        home, args.config = direct_config("shift", args.home)
    config = load_config(args.config, home=home)
    charter = load_charter(config)
    if config.get("workspace_read_only") and (
            args.shift_command in {"codex-thread", "claude-writer", "claude-close", "maintenance", "maintenance-reconcile"}
            or args.shift_command == "archive-check" and not (args.no_worktree or args.read_only or args.native_archived)
            or args.shift_command == "worktree-reclaim" and args.apply):
        raise ShiftError(f"{args.shift_command} requires an authorized writable workspace; "
                         "native session and cleanup ownership still apply")
    if args.shift_command == "charter":
        result = charter
    elif args.shift_command == "client-check":
        result = client_check(config)
        print_json(result)
        if not result["ok"]:
            raise SystemExit(1)
        return
    elif args.shift_command == "codex-captain":
        result = _codex_captain_command(config, args, home)
    elif args.shift_command == "codex-rename":
        result = _codex_rename_command(config, args)
    elif args.shift_command == "codex-readiness":
        result = codex_threads.readiness(**_codex_endpoint(config))
    elif args.shift_command == "claude-readiness":
        _require_claude_code(config)
        result = claude_readiness.readiness(config)
    elif args.shift_command == "claude-sessions":
        directories = args.cwd or [path for path in Path(config["worktrees"]).glob("*") if path.is_dir()]
        result = {"sessions": claude_code.inventory(directories)}
    elif args.shift_command == "intake":
        runner_token = os.environ.get("PHALANX_RUNNER_TOKEN")
        owner_token = os.environ.get("PHALANX_OWNER_TOKEN")
        if not runner_token or not owner_token:
            raise ShiftError("Delegated intake needs configured runner and owner credentials; never borrow a writer token")
        result = delegated_intake(
            APIClient(config["base_url"], runner_token).call,
            APIClient(config["base_url"], owner_token, captain_id=args.captain).call, config, charter,
            args.captain, args.source_session, args.request_id,
            json.loads(args.file.read_text(encoding="utf-8-sig")), existing_item=args.existing_item,
            captain_session=args.captain_session)
    else:
        token = os.environ.get("PHALANX_RUNNER_TOKEN")
        if not token:
            raise ShiftError("Set PHALANX_RUNNER_TOKEN for Captain commands")
        # Explicit heartbeat workflows retain their existing timing and wake semantics.
        if args.shift_command == "status":
            captain_id = args.as_captain
        elif args.shift_command in {"heartbeat", "wake", "handoff", "retirement-batch", "cleanup-handoff"}:
            captain_id = None
        else:
            captain_id = getattr(args, "captain", None)
        captain_session = (session_reference(args.by, config["runtime"])
                           if args.shift_command in {"archive-status", "archive-check", "archive-result",
                                                     "owner-cleanup-digest"} else None)
        api = APIClient(config["base_url"], token, captain_id=captain_id, captain_session=captain_session).call
        handlers = {
            "wake": lambda: _wake_command(api, config, charter, args.captain),
            "ack-reinforcement": lambda: api(f"/v1/captains/{_q(args.captain)}/reinforcement",
                                            method="PUT", body={"interval": args.interval}),
            "start": lambda: shift.start(api, charter, args.session_ref, args.parent,
                                         runtime=config["runtime"], config=config),
            "heartbeat": lambda: _heartbeat_command(api, config, charter, args),
            "status": lambda: {**shift.status(api, charter, args.captain or args.as_captain),
                               "dashboard_url": config["base_url"].rstrip("/") + "/operator/"},
            "current": lambda: api(captain_lookup_route(args.session_ref)),
            "issue-imports": lambda: issue_imports(api, needs_decision=args.needs_decision),
            "action": lambda: api(f"/v1/items/{_q(args.item)}/captain-actions", body={
                "captain_id": args.captain, "action": args.action, "reason": args.reason}),
            "hold": lambda: _hold_command(api, args),
            "record-delivery": lambda: _record_delivery_command(api, config, args),
            "escalate": lambda: escalate(api, args.captain, args.item, args.execution, reason=args.reason,
                                         action=args.action, clear=args.clear),
            "review-flag": lambda: review_flag(api, args.item, args.execution, args.kind, args.outcome,
                                               captain_id=args.captain),
            "handoff": lambda: {**shift.handoff(api, charter, args.captain, args.note,
                _shift_command(config, args.config, home), config=config), "maintenance": maintenance_status(config)},
            "cleanup-handoff": lambda: cleanup_handoff(api, args.captain),
            "retire-reconciler": lambda: api(f"/v1/reconcilers/{_q(args.runner_id)}", method="DELETE"),
            "retire-captain": lambda: api(f"/v1/captains/{_q(args.stale)}/retire", body=_retire_captain_body(args)),
            "archive-status": lambda: archive_status(api, args.session),
            "retirement-batch": lambda: retirement_batch(
                api, args.captain, args.by, json.loads(args.inventory.read_text(encoding="utf-8-sig")),
                runtime=config["runtime"]),
            "archive-check": lambda: archive_check(api, config, charter, args.session, args.by,
                item_id=args.item, worktree=args.worktree, no_worktree=args.no_worktree, read_only=args.read_only,
                native_archived=args.native_archived),
            "owner-cleanup-digest": lambda: owner_cleanup_digest(
                api, config, charter, args.by, json.loads(args.inventory.read_text(encoding="utf-8-sig")),
                previous_revision=args.previous_revision),
            "archive-result": lambda: archive_result(api, args.session, args.outcome, args.reason, args.by),
            "worktree-inventory": lambda: inventory(api, config, charter, repository_remotes(api)),
            "worktree-reclaim": lambda: exact_reclaim(
                config, args.target, args.authorization,
                lambda targets: reclaim(api, config, charter, repository_remotes(api), limit=len(targets),
                                        apply=True, targets=targets))
                if args.apply else reclaim(api, config, charter, repository_remotes(api), limit=args.limit),
            "maintenance": lambda: maintenance(config, lambda cursor, checkpoint: scheduled_preview(
                api, config, charter, repository_remotes(api), limit=DAILY_LIMIT,
                cursor=cursor, checkpoint=checkpoint)),
            "maintenance-reconcile": lambda: reconcile_maintenance(config, args.started_at, args.evidence),
            "launch": lambda: shift.launch_fill(api, config, charter, args.captain,
                independent_final_head_review=args.independent_final_head_review, charter_revision=args.charter_revision)
                if args.fill else shift.launch(api, config, charter, args.captain, args.item, replaces=args.replaces,
                independent_final_head_review=args.independent_final_head_review, charter_revision=args.charter_revision),
            "usage": lambda: _usage_command(api, args, config),
            "quota": lambda: _quota_command(api, config, args),
            "writer": lambda: _writer_command(api, args),
            "codex-thread": lambda: _codex_thread_command(api, config, args),
            "claude-captain": lambda: _claude_captain_command(api, config, args, setup, charter),
            "claude-writer": lambda: _claude_writer_command(api, config, args),
            "claude-close": lambda: _claude_close_command(api, config, charter, args),
            "withdraw": lambda: _withdraw_command(api, args),
            "publish": lambda: publication.publish(api, config, args.captain, args.item),
            "merge": lambda: host_merge.merge(api, config, args.captain, args.item),
        }
        result = handlers[args.shift_command]()
        # Kickoffs embed work_command, so flag a partial client adoption before writers launch.
        if args.shift_command in {"launch", "status"}:
            mismatch = client_mismatch(config)
            if mismatch is not None:
                result["client_mismatch"] = mismatch
    print_json(result)
