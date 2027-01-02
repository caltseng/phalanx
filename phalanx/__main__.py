import argparse
from importlib import import_module
import os
from pathlib import Path
import sys
from urllib.parse import urlencode
from uuid import uuid4

from .api_client import APIClient, quote_segment
from .cli_errors import GitHubError, ReconcilerError, WorkspaceError
from .edit_cli import configure_edit_parser, edit_item
from .json_utils import print_json


TARGET_HELP = ("checked_in (default) merges the PR once GitHub's required reviews and checks pass, "
               "ready_for_check_in stops at the ready PR; "
               "report delivers a Markdown report")
TARGETS = ("report", "ready_for_check_in", "checked_in")
DEFERRED_COMMANDS = (
    ("work", "work_cli", "a registered worker session's commands (writer token)"),
    ("reconcile", "reconciler", "observe GitHub and git for open items, run pre-PR checks, and notify on flags"),
    ("shift", "shift_cli", "a Captain's commands on the direct path (runner token)"),
    ("muster", "muster", "inspect an existing direct muster (never initializes state)"),
    ("deploy", "deployment", "explicit setup and foreground service entrypoints"),
)


class CommandParser(argparse.ArgumentParser):
    def __init__(self, *args, deferred=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.deferred = deferred

    def parse_known_args(self, args=None, namespace=None):
        # argparse calls this only for the selected subparser, including its --help.
        if self.deferred is not None:
            command, module_name = self.deferred
            module = import_module(f".{module_name}", __package__)
            getattr(module, f"configure_{command}_parser")(self)
            self.set_defaults(handler=getattr(module, f"run_{command}"))
            self.deferred = None
        return super().parse_known_args(args, namespace)


def prerequisite(value):
    upstream, separator, milestone = value.partition(":")
    if not upstream or (separator and milestone not in TARGETS):
        raise argparse.ArgumentTypeError(
            f"expected ITEM or ITEM:MILESTONE with milestone in {', '.join(TARGETS)}")
    return {"upstream_id": upstream, "milestone": milestone or "checked_in"}


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m phalanx")
    parser.add_argument("--api-url", default=os.environ.get("PHALANX_API_URL", "http://127.0.0.1:8000"))
    commands = parser.add_subparsers(dest="command", required=True, parser_class=CommandParser)
    register = commands.add_parser("register", help="register an expected repository remote")
    register.add_argument("repository")
    register.add_argument("remote")
    intake = commands.add_parser("intake", help="file a work item")
    intake.add_argument("repository", help="registered repository ID or its GitHub owner/name")
    intake.add_argument("goal")
    intake.add_argument("--target", choices=TARGETS, default="checked_in",
                        help=TARGET_HELP)
    intake.add_argument("--publication-mode", choices=["ready", "draft"], default="ready",
                        help="direct sessions: stop at a verified draft instead of promoting or merging")
    intake.add_argument("--key", help="reuse this key when retrying the same request")
    intake.add_argument("--label", help="group related items under this label on the work board")
    intake.add_argument("--after", type=prerequisite, action="append", default=[],
                        metavar="ITEM[:MILESTONE]",
                        help="wait for ITEM to reach MILESTONE (default checked_in); repeatable")
    intake.add_argument("--priority", choices=("low", "normal", "urgent"), default="normal")
    intake.add_argument("--context", action="append", default=[],
                        help="context link or note; repeatable")
    intake.add_argument("--accept", action="append", default=[],
                        help="acceptance criterion; repeatable")
    intake.add_argument("--quarantine-monitor", type=Path, metavar="FILE",
                        help="monitor JSON; enroll a passive quarantine soak on main that needs no writer")
    issue = commands.add_parser("ingest-issue", help="file a registered repository's GitHub issue")
    issue.add_argument("repository", help="registered repository ID or its GitHub owner/name")
    issue.add_argument("number", type=int, help="GitHub issue number in that repository")
    issue.add_argument("--target", choices=TARGETS, default="checked_in",
                       help=TARGET_HELP)
    issue.add_argument("--publication-mode", choices=["ready", "draft"], default="ready")
    issue.add_argument("--key", help="override the stable issue key for an intentional new import")
    inspect = commands.add_parser("inspect", help="show a work item and its current execution")
    inspect.add_argument("item_id")
    configure_edit_parser(commands.add_parser("edit", help="edit a queued work item"), prerequisite)
    inbox = commands.add_parser("inbox", help="show work awaiting owner input")
    inbox.add_argument("--limit", type=int, default=50)
    inbox.add_argument("--after-time", default="")
    inbox.add_argument("--after-id", default="")
    reply = commands.add_parser("reply", help="answer an active question")
    reply.add_argument("item_id")
    reply.add_argument("execution_id")
    reply.add_argument("answer")
    reply.add_argument("--version", type=int, required=True)
    reply.add_argument("--key", required=True, help="reuse this key when retrying the same reply")
    reply.add_argument("--answered-by", choices=("owner", "captain"), default="owner",
                       help="who answered: the owner, or the Captain triaging a routine question")
    handoff = commands.add_parser(
        "handoff", help="the owner hands items, or a Captain's whole shift, to another live Captain")
    handoff.add_argument("item_id", nargs="*", help="items to hand off")
    handoff.add_argument("--from", dest="source", metavar="CAPTAIN",
                         help="hand off this Captain's whole shift instead, and end its registration")
    handoff.add_argument("--to", dest="destination", metavar="CAPTAIN", required=True,
                         help="the live Captain that takes over, on any runtime")
    handoff.add_argument("--reason", help="why, shown to both Captains")
    handoff.add_argument("--key", help="reuse the printed key when retrying the same handoff")
    onboard = commands.add_parser(
        "onboard", help="register, clone, map and configure validation for a target repository, "
                        "then report what is still missing")
    onboard.add_argument("repository", help="Phalanx repository ID")
    onboard.add_argument("--config", required=True, type=Path, help="Captain config to update")
    onboard.add_argument("--state", required=True, type=Path, help="workspace preparation scratch directory")
    onboard.add_argument("--remote", help="origin URL to register and clone")
    onboard.add_argument("--checkout", help="local clone path; cloned when absent or empty")
    onboard.add_argument("--base-branch", help="default: the existing mapping, then origin/HEAD")
    browsers = commands.add_parser("provision-playwright", help="import an operator-prepared Playwright browser cache")
    browsers.add_argument("--environment", required=True, type=Path, help="private prepared checks environment")
    browsers.add_argument("--descriptor", required=True, type=Path, help="reviewed playwright-core browsers.json")
    browsers.add_argument("--cache", required=True, type=Path, help="browser cache prepared by the operator")
    cancel = commands.add_parser("cancel", help="cancel an item's current execution")
    cancel.add_argument("item_id")
    cancel.add_argument("--reason", required=True)
    cancel.add_argument("--reason-category", help="cancellation category (validated by the server)")
    disposition = cancel.add_mutually_exclusive_group()
    disposition.add_argument("--superseded-by", action="append", metavar="ITEM_ID",
                             help="retarget dependent edges to replacement items (repeatable)")
    disposition.add_argument("--drop-dependent-edges", action="store_true",
                             help="remove this prerequisite from open dependents")
    disposition.add_argument("--cascade-cancel", action="store_true",
                             help="request cancellation of all open dependents, recursively")
    cancel.add_argument("--execution", help="pin cancellation to this inspected execution ID; requires --version")
    cancel.add_argument("--version", type=int, help="pin cancellation to this inspected execution version")
    cancel.add_argument("--repair-retirement", action="store_true",
                        help="retire verified redundant intake only if no writer or attempt is active")
    rerun = commands.add_parser("rerun", help="rerun a closed item as a passive quarantine monitor")
    rerun.add_argument("item_id")
    rerun.add_argument("--quarantine-monitor", type=Path, metavar="FILE", required=True,
                       help="monitor JSON: fix, merged_at, tests and optional required")
    rerun.add_argument("--execution", help="pin to this inspected execution ID; requires --version")
    rerun.add_argument("--version", type=int, help="pin to this inspected execution version")
    delivered = commands.add_parser(
        "record-delivery", help="record checked_in for an item whose PR was verified merged outside a Phalanx writer")
    delivered.add_argument("item_id")
    delivered.add_argument("--pr", required=True, help="the merged PR's GitHub URL")
    delivered.add_argument("--reason", required=True, help="who delivered it and why no writer did")
    delivered.add_argument("--base", help="repository base branch when the item sets no target_branch")
    delivered.add_argument("--execution", help="pin to this inspected execution ID; requires --version")
    delivered.add_argument("--version", type=int, help="pin to this inspected execution version")
    delivered.add_argument("--repair", action="store_true",
                           help="repair a cancelled execution whose merge is verified")
    review = commands.add_parser(
        "review-flag", help="record the outcome of reviewing a past merge flag; removes the open flag and keeps the record")
    review.add_argument("item_id")
    review.add_argument("execution_id")
    review.add_argument("--kind", required=True, help="the flag's kind, for example merge_outside_check_in_target")
    review.add_argument("--outcome", required=True, help="what you verified and concluded")
    dispatch = commands.add_parser("dispatch", help="show or change dispatch pauses")
    dispatch_actions = dispatch.add_subparsers(dest="dispatch_action", required=True)
    dispatch_actions.add_parser("status", help="show capacity, global and scoped pauses, and provider quota")
    for action, help_text in (("pause", "pause new dispatch globally or for one Captain runtime/account"),
                              ("resume", "resume global or scoped dispatch")):
        parser_ = dispatch_actions.add_parser(action, help=help_text)
        parser_.add_argument("--runtime", help="Captain runtime scope, such as codex or copilot-app; "
                                               "omit to change the global pause")
        parser_.add_argument("--account", help="one account of --runtime; omit for every account")
        if action == "pause":
            parser_.add_argument("--reason", help="visible reason; required with --runtime")
    threshold = dispatch_actions.add_parser(
        "quota-threshold", help="pause a Captain scope when reported remaining quota falls to PERCENT; 0 turns it off")
    threshold.add_argument("percent", metavar="PERCENT", help="remaining-quota percentage, or 0 to disable")
    merge = commands.add_parser("merge", help="let this runner's host merge for writers that cannot sign in to GitHub")
    merge_actions = merge.add_subparsers(dest="merge_action", required=True)
    merge_actions.add_parser("list", help="show what you allowed or withdrew, and waiting merge requests")
    allow = merge_actions.add_parser("allow", help="allow one PR, or every sandboxed PR of a repository or runtime")
    scope = allow.add_mutually_exclusive_group(required=True)
    scope.add_argument("--item", help="this work item's primary PR")
    scope.add_argument("--repository", help="standing choice for a registered repository ID")
    scope.add_argument("--runtime", help="standing choice for a writer runtime, such as codex")
    withdraw = merge_actions.add_parser("withdraw", help="withdraw a permission")
    withdraw.add_argument("authorization_id", help="its ID from `merge list`")
    for command, module, help_text in DEFERRED_COMMANDS:
        commands.add_parser(command, help=help_text, deferred=(command, module))
    return parser


def _run_onboard(args):
    from .onboarding import onboard
    from .registries import check_registries
    result = onboard(
        args.config, args.state, args.repository, remote=args.remote, checkout=args.checkout,
        base_branch=args.base_branch,
        owner_token=os.environ.get("PHALANX_OWNER_TOKEN"),
        runner_token=os.environ.get("PHALANX_RUNNER_TOKEN"),
        github_token=os.environ.get("PHALANX_GITHUB_TOKEN"),
    )
    # Informational: unreachable registries never make onboarding incomplete.
    return {**result, "registries": check_registries()}


OWNER_COMMANDS = ("register", "intake", "ingest-issue", "inbox", "reply", "cancel", "rerun", "record-delivery", "review-flag",
                  "inspect", "edit", "dispatch", "merge", "handoff")


def _dispatch(api, args):
    route = "/v1/dispatch/settings"
    if args.dispatch_action == "status":
        return api(route)
    if args.dispatch_action == "quota-threshold":
        try:
            percent = int(args.percent)
        except ValueError:
            percent = args.percent
        return api(route, body={"quota_pause_percent": percent}, method="PUT")
    if args.runtime is None and args.account is None:
        return api(route, body={"paused": args.dispatch_action == "pause"}, method="PUT")
    scope = {field: value for field in ("runtime", "account")
             if (value := getattr(args, field)) is not None}
    if args.dispatch_action == "resume":
        return api(route, body={"resume_scope": scope}, method="PUT")
    if args.reason is not None:
        scope["reason"] = args.reason
    return api(route, body={"pause_scope": scope}, method="PUT")


def _merge(api, args):
    route = "/v1/merge-authorizations"
    if args.merge_action == "list":
        return api(route)
    if args.merge_action == "withdraw":
        return api(route + "/withdraw", body={"id": args.authorization_id})
    return api(route, body={field: value for field, value in (
        ("item_id", args.item), ("repository_id", args.repository), ("runtime", args.runtime)) if value is not None})


def _handoff(api, args):
    if bool(args.item_id) == bool(args.source):
        raise ValueError("Name the items to hand off, or --from CAPTAIN for its whole shift")
    if not sys.stdin.isatty():
        raise ValueError("Only the owner hands work off. Run this yourself in a terminal, or use Hand off in Scribe; "
                         "agents cannot grant it to themselves")
    captain = api(f"/v1/captains/{quote_segment(args.destination)}")
    subject = f"Captain {args.source}'s whole shift" if args.source else f"{len(args.item_id)} item(s)"
    place = " on ".join(filter(None, (captain.get("runtime"), captain.get("machine_name"))))
    key = args.key or str(uuid4())
    print(f"Hand {subject} to Captain {captain['id']} ({place or 'unknown runtime'}). "
          f"Key {key}; reuse it with --key if the outcome is uncertain.", file=sys.stderr)
    print("Type yes to continue: ", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip().lower() != "yes":
        raise ValueError("Nothing was handed off")
    body = {"destination_captain_id": args.destination}
    if args.source:
        body["source_captain_id"] = args.source
    else:
        body["item_ids"] = args.item_id
    if args.reason is not None:
        body["reason"] = args.reason
    return api("/v1/handoffs", key=key, body=body)


def _run_owner(args):
    token = os.environ.get("PHALANX_OWNER_TOKEN")
    if not token:
        raise ValueError("PHALANX_OWNER_TOKEN is required for this command")
    api = APIClient(args.api_url, token, timeout=10).call
    if args.command == "register":
        return api("/v1/repositories", body={"id": args.repository, "remote": args.remote})
    if args.command == "intake":
        body = {"repository_id": args.repository, "goal": args.goal, "target": args.target,
                "context_links": args.context, "acceptance_criteria": args.accept,
                "priority": args.priority, "publication_mode": args.publication_mode}
        if args.after:
            body["dependencies"] = args.after
        if args.label is not None:
            body["label"] = args.label
        if args.quarantine_monitor is not None:
            from .quarantine import enroll
            return enroll(api, "/v1/items", {**body, "target_branch": "main"}, args.quarantine_monitor, key=args.key)
        return api("/v1/items", key=args.key, body=body)
    if args.command == "ingest-issue":
        from .issue_intake import ingest_issue
        return ingest_issue(api, args.repository, args.number, args.target,
                            key=args.key, publication_mode=args.publication_mode)
    if args.command == "inbox":
        query = {"limit": args.limit, "after_time": args.after_time}
        if args.after_id:
            query["after_id"] = args.after_id
        return api("/v1/owner/inbox?" + urlencode(query))
    if args.command == "dispatch":
        return _dispatch(api, args)
    if args.command == "merge":
        return _merge(api, args)
    if args.command == "handoff":
        return _handoff(api, args)
    item = quote_segment(args.item_id)
    if args.command == "record-delivery":
        from .external_delivery import record_external_delivery
        return record_external_delivery(api, args.item_id, args.pr, args.reason, base_branch=args.base,
                                        execution_id=args.execution, version=args.version, repair=args.repair)
    if args.command == "review-flag":
        from .flag_actions import review_flag
        return review_flag(api, args.item_id, args.execution_id, args.kind, args.outcome)
    if args.command == "edit":
        return edit_item(api, item, args)
    if args.command == "rerun":
        from .quarantine import enroll
        if (args.execution is None) != (args.version is None):
            raise ValueError("Specify both --execution and --version to rerun an inspected execution")
        execution = api(f"/v1/items/{item}")["execution"]
        target = execution["state"]["target"]
        execution_id, version = execution["id"], execution["version"]
        if args.execution is not None:
            # The server checks the pin, so a retry after a lost response replays the saved receipt.
            execution_id, version = args.execution, args.version
        return enroll(api, f"/v1/items/{item}/executions/{quote_segment(execution_id)}/rerun",
                      {"expected_version": version, "target": target},
                      args.quarantine_monitor, key=f"rerun-{execution_id}-{version}")
    if args.command == "reply":
        return api(f"/v1/items/{item}/executions/{quote_segment(args.execution_id)}/reply", key=args.key,
                   body={"expected_version": args.version, "answer": args.answer, "answered_by": args.answered_by})
    if args.command == "cancel":
        if (args.execution is None) != (args.version is None):
            raise ValueError("Specify both --execution and --version to cancel an inspected execution")
        if args.repair_retirement and args.execution is None:
            raise ValueError("Repair retirement requires the inspected --execution and --version")
        execution_id, version = args.execution, args.version
        if execution_id is None:
            execution = api(f"/v1/items/{item}")["execution"]
            execution_id, version = execution["id"], execution["version"]
        body = {"expected_version": version, "reason": args.reason}
        if args.reason_category is not None:
            body["reason_category"] = args.reason_category
        if args.superseded_by:
            body["superseded_by"] = args.superseded_by
        if args.drop_dependent_edges:
            body["drop_dependent_edges"] = True
        if args.cascade_cancel:
            body["cascade_cancel"] = True
        if args.repair_retirement:
            body["repair_retirement"] = True
        return api(f"/v1/items/{item}/executions/{quote_segment(execution_id)}/cancel",
                   key=f"cancel-{execution_id}-{version}",
                   body=body)
    return api(f"/v1/items/{item}")


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command in OWNER_COMMANDS:
            result = _run_owner(args)
        elif args.command == "onboard":
            result = _run_onboard(args)
        elif args.command == "provision-playwright":
            from .prepared_checks import provision_playwright
            result = provision_playwright(args.environment, args.descriptor, args.cache)
        else:
            result = args.handler(args)
        if args.command in {"deploy", "reconcile"}:
            if result:
                parser.exit(result if args.command == "deploy" else 1)
        elif args.command in {*OWNER_COMMANDS, "onboard", "provision-playwright"}:
            print_json(result)
            if args.command == "onboard" and not result["complete"]:
                parser.exit(1)
    except (OSError, ValueError, WorkspaceError, GitHubError,
            ReconcilerError) as error:
        parser.exit(1, f"phalanx: {error}\n")


if __name__ == "__main__":
    main()
