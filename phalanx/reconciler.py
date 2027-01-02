"""Background reconciler: observe delivery, reconcile source issues, and run trusted pre-PR checks.

It never changes an execution's state and never blocks work. The server derives
flags from what it posts; it also keeps deduplicated flaky-test suspicion flags (see flaky.py).
Local check results are reported, never gated on.
"""

from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from functools import partial
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import urlencode
from uuid import uuid4

from .api_client import APIClient, APIError, ExecutionPaginationError, iter_executions, quote_segment, repository_remotes
from .quarantine import observe as observe_quarantine
from .cli_errors import ReconcilerError
from .file_lock import try_file_lock, wait_file_lock
from .flag_actions import owner_cleanup_flag
from .git import run_git
from .github import DEPLOYMENT_WINDOW, GitHubClient, GitHubError, github_repository, merge_method
from .github_checks import collect_github_checks
from .issue_closure import close_delivered_issue
from .flaky import FLAG_PREFIX, LEDGER, WINDOW, Ledger, evidence_time, execution_signals, flag_kind, quarantine_flags, run_evidence, sync_flags
from .local_checks import CheckCommandError, run_check
from .muster import direct_config, resolve_home
from .json_utils import print_json, unique_object
from .priority import foreground_priority
from .reconciler_status import (
    LIVE_LOCK, STATE_LOCK, PassReceipt, holder_description, reconcile_status, timestamp,
)
from .tool_path import distrust_writer_directories
from .transitions import item_branch
from .validation import Phase, PreOutcome
from .validation_policy import ValidationPolicyError, load_validation_policy
from .workspaces import WorkspaceError, WorkspaceManager

PASS_SECONDS = 120
HEARTBEAT_SECONDS = 60
# GitHub may rate-limit without saying for how long.
BACKOFF_SECONDS = 60
# Newest base-branch commits searched for a pass after a failed post-merge check.
RECOVERY_COMMITS = 20
# Recorded post-merge failures rechecked per repository each pass; the rest take turns.
RECOVERY_CHECKS = 5
MAX_REASON = 4000
MAX_CONFIG_BYTES = 1024 * 1024
_HIDDEN = {"PHALANX_RUNNER_TOKEN", "PHALANX_OWNER_TOKEN", "PHALANX_GITHUB_TOKEN"}
_REPOSITORY_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


git = partial(run_git, error=ReconcilerError)


def _clip(text):
    return text[:MAX_REASON].strip() or "No detail"


def _invalid_constant(value):
    raise ValueError(f"Non-JSON numeric constant: {value}")


def load_reconciler_config(path):
    """Read and validate a bounded reconciler config without accepting partial or ambiguous JSON."""
    path = Path(path).resolve()
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ValueError("configuration exceeds the 1 MiB limit")
        config = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object,
                            parse_constant=_invalid_constant)
    except (OSError, UnicodeError, ValueError, RecursionError) as error:
        raise ReconcilerError(f"Cannot load reconciler config {path}: {_clip(str(error))}") from None
    if (not isinstance(config, dict)
            or any(not isinstance(config.get(key), str) or not config[key].strip()
                   for key in ("base_url", "reconciler_id"))
            or not isinstance(config.get("repositories"), dict)):
        raise ReconcilerError(f"Invalid reconciler config {path}: needs base_url, reconciler_id and repositories")
    for repo, mapping in config["repositories"].items():
        if not isinstance(repo, str) or not _REPOSITORY_ID.fullmatch(repo):
            raise ReconcilerError(f"Invalid reconciler config {path}: repository IDs must use letters, digits, _ or -")
        if (not isinstance(mapping, dict)
                or not isinstance(mapping.get("checkout"), str) or not mapping["checkout"].strip()
                or not isinstance(mapping.get("base_branch"), str) or not mapping["base_branch"].strip()):
            raise ReconcilerError(f"Invalid reconciler config {path}: {repo} needs checkout and base_branch")
        check = mapping.get("post_merge_check")
        if check is not None and (not isinstance(check, str) or not check.strip() or len(check) > 255):
            raise ReconcilerError(
                f"Invalid reconciler config {path}: {repo} post_merge_check must be a non-empty check-run name "
                "(up to 255 characters)")
    if "validation_policy" in config and (
            not isinstance(config["validation_policy"], str)
            or not config["validation_policy"].strip()
            or not Path(config["validation_policy"]).is_absolute()):
        raise ReconcilerError(f"Invalid reconciler config {path}: validation_policy must be an absolute path")
    if "notify_command" in config and (
            not isinstance(config["notify_command"], list) or not config["notify_command"]
            or not all(isinstance(part, str) and part for part in config["notify_command"])):
        raise ReconcilerError(f"Invalid reconciler config {path}: notify_command must be a non-empty argv list")
    distrust_writer_directories(config)
    return config


class Reconciler:
    def __init__(self, config, state, api, *, github_token, notify=None,
                 clock=time.monotonic, github_client=GitHubClient, config_path=None):
        self.config = config
        self.config_path = None if config_path is None else Path(config_path).resolve()
        self.state = Path(state).resolve()
        self.api = api
        self.github_token = github_token
        self.notify = notify
        self.clock = clock
        self.github_client = github_client
        self.backoff = {}
        self.remotes = {}
        self.notified = set()
        self.missing_mapping_diagnostic = frozenset()
        self.config_diagnostic = None
        self.last_heartbeat = None
        self.pass_receipt = None
        self.ledger = Ledger(self.state / LEDGER)
        self.base_runs = {}
        self.base_checks = {}
        self.failure_turns = {}
        for repo, mapping in config.get("repositories", {}).items():
            check = mapping.get("post_merge_check")
            if check is not None and (not isinstance(check, str) or not check.strip() or len(check) > 255):
                raise ReconcilerError(f"{repo}: post_merge_check must be a non-empty check-run name (up to 255 characters)")

    def run_pass(self):
        """Observe open work and opted-in deployments, run local checks, and notify the owner."""
        errors, jobs = [], []
        config_error = self.refresh_config()
        if config_error:
            errors.append(config_error)
        self.heartbeat(force=True)
        remotes = repository_remotes(self.api.call)
        fetched, policies, soaks = {}, {}, {}
        observed = 0
        missing_repositories = {}
        self.ledger = Ledger.load(self.state / LEDGER)
        self.ledger.prune(datetime.now(UTC))
        self.base_runs, self.base_checks, links = {}, {}, {}
        for execution in self.executions(errors):
            self.heartbeat()
            try:
                repo = execution["repository_id"]
                if execution.get("outcome") is None:
                    links.update(dict.fromkeys(((repo, flag) for flag in quarantine_flags(execution)), execution["item_id"]))
                if repo in self.config.get("repositories", {}):
                    self.record_signals(execution)
                if repo not in self.config.get("repositories", {}):
                    missing_repositories[repo] = missing_repositories.get(repo, 0) + 1
                    continue
                if self.backoff.get(repo, 0) > self.clock():
                    continue
                monitor = execution.get("quarantine_soak")
                if monitor and not monitor.get("action") and execution["status"] == "waiting_for_external":
                    repository = github_repository(remotes.get(repo, ""))
                    if not repository:
                        raise ReconcilerError(f"{repo} has no registered github.com remote")
                    github = self.github_client(*repository.split("/"), token=self.github_token)
                    posted, job = observe_quarantine(self.api.call, github, execution, soaks), None
                else:
                    posted, job = self.observe(execution, remotes.get(repo, ""), fetched, policies)
            except GitHubError as error:
                if error.retry_after_seconds is not None:
                    # A rate-limited repo waits; other repos keep going.
                    self.backoff[repo] = self.clock() + max(error.retry_after_seconds, BACKOFF_SECONDS)
                errors.append(f"{execution['item_id']}: {error}")
                continue
            except (ReconcilerError, ValidationPolicyError, ValueError) as error:
                errors.append(f"{execution['item_id']}: {error}")
                continue
            except Exception as error:
                # Isolate unexpected item failures too; the pass log must identify them.
                errors.append(f"{execution['item_id']}: {type(error).__name__}: {error}")
                continue
            observed += posted
            if job is not None:
                jobs.append(job)
        missing_ids = frozenset(missing_repositories)
        if missing_ids != self.missing_mapping_diagnostic:
            self.missing_mapping_diagnostic = missing_ids
            if missing_ids:
                details = ", ".join(
                    f"{repo} ({missing_repositories[repo]} active)"
                    for repo in sorted(missing_ids)[:20]
                )
                omitted = len(missing_ids) - 20
                if omitted > 0:
                    details += f", and {omitted} more"
                config_path = self.config_path or Path("<reconciler config>")
                errors.append(_clip(
                    f"Active executions use repositories without reconciler mappings: {details}. "
                    f"Add each verified checkout and base_branch to repositories in {config_path}; "
                    "the reconciler will observe them on the next pass."
                ))
        self.discover_source_issues(remotes, errors)
        # Checks run after observing, so a long suite never delays an observation in this pass.
        for path, head, checkout, checks in jobs:
            try:
                failures = self.run_checks(checkout, head, checks)
                self.api.call(path, {"head": head, "failures": failures})
            except (APIError, ReconcilerError, OSError, subprocess.SubprocessError) as error:
                errors.append(f"{path}: {error}")
        try:
            resolutions = self.flaky_resolutions(remotes)
            sync_flags(self.api.call, self.ledger, links, resolutions=resolutions)
        except (APIError, ExecutionPaginationError, ReconcilerError) as error:
            errors.append(f"flaky tests: {error}")
        try:
            self.ledger.save()
        except OSError as error:
            errors.append(f"flaky tests: cannot save {LEDGER}: {error}")
        try:
            self.notify_owner()
        except (APIError, ReconcilerError) as error:
            errors.append(f"flags: {error}")
        return {"observed": observed, "checked": len(jobs), "errors": errors}

    def refresh_config(self):
        """Apply complete valid mapping updates; retain the last good config on any error."""
        if self.config_path is None:
            return None
        try:
            updated = load_reconciler_config(self.config_path)
            current_settings = {key: value for key, value in self.config.items() if key != "repositories"}
            updated_settings = {key: value for key, value in updated.items() if key != "repositories"}
            changed = sorted(key for key in current_settings.keys() | updated_settings.keys()
                             if current_settings.get(key) != updated_settings.get(key))
            if changed:
                raise ReconcilerError(
                    f"Changes to {', '.join(changed)} in {self.config_path} require a safe reconciler restart; "
                    "only repository mappings reload while running, so the reconciler keeps its last valid "
                    "configuration."
                )
        except ReconcilerError as error:
            message = _clip(str(error))
            if message == self.config_diagnostic:
                return None
            self.config_diagnostic = message
            return message
        self.config.clear()
        self.config.update(updated)
        self.config_diagnostic = None
        return None

    def discover_source_issues(self, remotes, errors):
        repos = [repo for repo, remote in remotes.items()
                 if repo in self.config.get("repositories", {}) and github_repository(remote)
                 and self.backoff.get(repo, 0) <= self.clock()]
        supported = True
        for start in range(0, len(repos), 10):
            batch = repos[start:start + 10]
            pages = {}
            if supported:
                try:
                    self.heartbeat()
                    pages = self.api.call("/v1/issue-closure-discovery?" + urlencode({"repository_id": batch}, doseq=True))
                    if not isinstance(pages, dict) or pages.keys() != set(batch):
                        raise ReconcilerError("Invalid source issue closure discovery response")
                except (APIError, ReconcilerError) as error:
                    pages = {}
                    if isinstance(error, APIError) and error.status == 404:
                        supported = False
                    else:
                        errors.append(f"Source issue closure discovery: {error}")
                        if isinstance(error, APIError) and error.status in (401, 403):
                            return
            for repo in batch:
                page = pages.get(repo)
                if repo in pages and (not isinstance(page, dict) or not isinstance(page.get("items"), list)
                                      or "next_cursor" not in page
                                      or not isinstance(page["next_cursor"], (str, type(None)))):
                    errors.append(f"{repo}: invalid source issue closure discovery page")
                    page = None
                if page is not None and not page["items"] and page["next_cursor"] is None:
                    continue
                self.reconcile_source_issues(repo, remotes[repo], errors, first_page=page)

    def reconcile_source_issues(self, repo, remote, errors, *, first_page=None):
        repository = github_repository(remote)
        if repository is None:
            return
        route = f"/v1/repositories/{quote_segment(repo)}/issue-closures"
        after = ""
        try:
            for index in range(100):
                self.heartbeat()
                page = first_page if index == 0 and first_page is not None else self.api.call(
                    route + (f"?after={quote_segment(after)}" if after else ""))
                for row in page["items"]:
                    self.heartbeat()
                    execution = (f"/v1/items/{quote_segment(row['item_id'])}"
                                 f"/executions/{quote_segment(row['execution_id'])}/issue-closure")
                    claim = {"claim_id": uuid4().hex}
                    try:
                        job = self.api.call(execution, claim)
                        if not job["claimed"]:
                            continue
                        github = self.github_client(*repository.split("/"), token=self.github_token)
                        outcome, reason = close_delivered_issue(
                            github, job, lambda reserve: self.api.call(execution, {**claim, "reserve_comment": reserve}))
                        self.api.call(execution, {**claim, "outcome": outcome, "reason": _clip(reason)[:400]})
                    except GitHubError as error:
                        errors.append(f"{row['item_id']}: source issue closure: {error}")
                        if error.retry_after_seconds is not None:
                            self.backoff[repo] = self.clock() + max(error.retry_after_seconds, BACKOFF_SECONDS)
                            return
                    except (APIError, ReconcilerError, ValueError) as error:
                        errors.append(f"{row['item_id']}: source issue closure: {error}")
                cursor = page["next_cursor"]
                if cursor is None:
                    return
                if cursor <= after:
                    raise ReconcilerError("Source issue closure pagination did not advance")
                after = cursor
            raise ReconcilerError("Source issue closure exceeded the 100-page reconciliation bound")
        except (APIError, ReconcilerError) as error:
            errors.append(f"{repo}: source issue closures: {error}")

    def heartbeat(self, force=False):
        now = self.clock()
        if force or self.last_heartbeat is None or now - self.last_heartbeat >= HEARTBEAT_SECONDS:
            self.api.call(f"/v1/reconcilers/{quote_segment(self.config['reconciler_id'])}/heartbeat", {
                "deployment_checks": {repo: mapping.get("post_merge_check")
                                      for repo, mapping in self.config.get("repositories", {}).items()},
            })
            self.last_heartbeat = now
            if self.pass_receipt is not None:
                self.pass_receipt.heartbeat()

    @contextmanager
    def heartbeating(self):
        """Keep heartbeating while a long check runs, so the reconciler isn't flagged stale."""
        stop = threading.Event()

        def beat():
            while not stop.wait(HEARTBEAT_SECONDS):
                try:
                    self.heartbeat(force=True)
                except (APIError, ReconcilerError) as error:
                    print(f"reconciler heartbeat failed: {error}", file=sys.stderr, flush=True)
        thread = threading.Thread(target=beat, name="reconciler-heartbeat", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def executions(self, errors):
        def scan(label, kind, **filters):
            try:
                yield from iter_executions(self.api.call, kind, **filters)
            except ExecutionPaginationError as error:
                errors.append(f"{label}: {error}")

        yield from scan("Open work", "open")
        for execution in scan("Closed ready-for-check-in work", "closed",
                              outcome="ready_for_check_in", pending_ready_pr="true"):
            primary = execution.get("primary_pr_url")
            observed = execution.get("pr") or {}
            if (execution.get("stage") == "delivery" and primary
                    and not (observed.get("url") == primary and observed.get("state") in ("closed", "merged"))):
                yield execution
        for execution in scan("Stopped executions with pending PRs", "closed", pending_terminal_pr="true"):
            if execution.get("outcome") in ("cancelled", "failed") and execution.get("primary_pr_url"):
                yield execution
        failures = {}
        for execution in self.deployments(scan, errors):
            repo = execution["repository_id"]
            deployment = execution.get("deployment") or {}
            if (deployment.get("state") == "failed"
                    and deployment.get("check_name") == self.config["repositories"][repo]["post_merge_check"]):
                failures.setdefault(repo, []).append(execution)
            else:
                yield execution
        for repo, recorded in failures.items():
            # Least recently checked first. Shuffling the unchecked ones keeps restarts from favoring the same few.
            random.shuffle(recorded)
            recorded.sort(key=lambda execution: self.failure_turns.get(execution["id"], 0))
            for execution in recorded[:RECOVERY_CHECKS]:
                if self.backoff.get(repo, 0) > self.clock():
                    break  # Keep the unread failures' turns.
                self.failure_turns[execution["id"]] = max(self.failure_turns.values(), default=0) + 1
                yield execution

    def deployments(self, scan, errors):
        """Checked-in executions whose post-merge check still needs observing."""
        mappings = {repo: mapping for repo, mapping in self.config.get("repositories", {}).items()
                    if mapping.get("post_merge_check")}
        if not mappings:
            return
        cutoff = datetime.now(UTC) - DEPLOYMENT_WINDOW
        supported = False

        def deployment_page(path):
            nonlocal supported
            page = self.api.call(path)
            supported = True
            return page

        for repo, mapping in mappings.items():
            try:
                yield from iter_executions(
                    deployment_page, "closed", endpoint="/v1/operator/deployment-candidates",
                    repository=repo, base_branch=mapping["base_branch"],
                    check_name=mapping["post_merge_check"], closed_after=cutoff.isoformat(),
                )
            except APIError as error:
                if not supported and error.status == 404:
                    break
                supported = True
                errors.append(f"Recent deployments ({repo}): {error}")
        else:
            return

        for execution in scan("Recent deployments", "closed"):
            # Closed pages are newest first; don't walk historical pages.
            if datetime.fromisoformat(execution["closed_at"]) <= cutoff:
                break
            mapping = mappings.get(execution["repository_id"])
            deployment = execution.get("deployment") or {}
            if (execution.get("outcome") == "checked_in" and mapping
                    and (execution.get("target_branch") or mapping["base_branch"]) == mapping["base_branch"]
                    and not (deployment.get("state") == "deployed"
                             and deployment.get("check_name") == mapping["post_merge_check"])):
                yield execution

    def observe(self, execution, remote, fetched, policies):
        """Post what GitHub and git show for one execution. Return (posted, local check job or None)."""
        item_id, repo = execution["item_id"], execution["repository_id"]
        if execution["target"] == "report":
            return 0, None
        mapping = self.config["repositories"][repo]
        base = execution.get("target_branch") or mapping["base_branch"]
        if execution.get("outcome") == "checked_in" and base != mapping["base_branch"]:
            return 0, None
        repository = github_repository(remote)
        if repository is None:
            raise ReconcilerError(f"{repo} has no registered github.com remote")
        owner, name = repository.split("/")
        github = self.github_client(owner, name, token=self.github_token)
        branch = item_branch(item_id)
        primary = execution.get("primary_pr_url")
        stopped = execution.get("outcome") in ("cancelled", "failed")
        if execution.get("outcome") == "checked_in":
            primary = primary or execution["output"]["url"]
        if stopped:
            pull = github.get_pull_request(int(primary.rstrip("/").rsplit("/", 1)[1]))
            if pull.state != "closed":
                return 0, None
            duplicate_count = None
        else:
            pull, duplicate_count = self.find_pull(github, owner, branch, primary)
        body = {"observed_at": datetime.now(UTC).isoformat()}
        checks = ()
        evidence = recovery_error = None
        if pull is None:
            if execution.get("outcome") == "ready_for_check_in":
                raise ReconcilerError("Completed ready execution's primary PR was not found")
            checkout = self.checkout(repo, remote, fetched)
            # With no remote branch there is nothing to flag, but posting keeps the observation fresh.
            if not git(checkout, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}",
                       check=False, allowed_returncodes=(0, 1)).returncode:
                body["merged_branch"] = git(
                    checkout, "merge-base", "--is-ancestor", f"refs/remotes/origin/{branch}",
                    f"refs/remotes/origin/{base}", check=False, allowed_returncodes=(0, 1),
                ).returncode == 0
        else:
            body["target_base"] = base
            if duplicate_count is not None:
                body["duplicate_count"] = duplicate_count
            body["pr"] = {
                "number": pull.number, "state": pull.state, "merged": bool(pull.merged), "draft": pull.draft,
                "head_ref": pull.head_ref, "head_sha": pull.head_sha, "base_ref": pull.base_ref,
                "base_sha": pull.base_sha, "merge_commit": pull.merge_commit_sha, "mergeable": pull.mergeable,
                "additions": pull.additions, "deletions": pull.deletions,
            }
            if pull.merged:
                body["pr"]["merged_at"] = pull.merged_at
            if not stopped and pull.merged and pull.merge_commit_sha and pull.base_ref == base:
                # The server records how and when the PR merged with the delivery.
                if execution.get("outcome") != "checked_in":
                    body["pr"]["merge_method"] = merge_method(github, pull.merge_commit_sha, pull.head_sha, base)
                if execution.get("outcome") == "ready_for_check_in":
                    verified_head = execution["output_revision"]["head"]
                    if pull.head_sha != verified_head and github.is_on_branch(verified_head, pull.head_sha):
                        body["pr"]["merged_head_ancestor"] = verified_head
                check = self.config["repositories"][repo].get("post_merge_check")
                # Deployment outages must not delay recording the merge itself.
                if check and execution.get("outcome") == "checked_in":
                    body["deployment"], recovery_error = self.deployment(
                        github, repo, pull.merge_commit_sha, check, base, execution.get("deployment"))
            draft_only = execution["publication_mode"] == "draft"
            if pull.state == "open" and not draft_only and execution.get("outcome") != "ready_for_check_in":
                policy = self.policy(repo, policies)
                required = policy and (policy.draft_checks if pull.draft else policy.ready_checks)
                # None means the policy doesn't establish this phase's checks, so there is nothing to report.
                if required is not None:
                    collected = collect_github_checks(
                        github, pull, Phase.DRAFT if pull.draft else Phase.READY, required)
                    # An incomplete read (rate limit, transport error, or the PR moving) posts nothing,
                    # so the previous observation's checks stand until the repo's backoff ends.
                    if collected.retry_after_seconds is not None:
                        raise GitHubError("collect checks", "; ".join(collected.gate.reasons),
                                          retry_after_seconds=collected.retry_after_seconds)
                    body["checks"] = collected.gate.state
                    body["check_reasons"] = [_clip(reason) for reason in collected.gate.reasons[:20]]
                    if collected.head_runs:
                        evidence = collected.head_runs
                if policy is not None:
                    checks = policy.local_checks or ()
                body["feedback"] = [_clip(text) for _, text in self.feedback(github, pull.number)[:50]]
        execution_path = f"/v1/items/{quote_segment(item_id)}/executions/{quote_segment(execution['id'])}"
        result = self.api.call(execution_path + "/github-observation", body)
        if recovery_error is not None:
            raise recovery_error  # The known failure is posted; now log the error and back off.
        if evidence is not None:
            self.record_runs(github, repo, base, pull, evidence)
        if not checks or result["local_checks_recorded"]:
            return 1, None
        return 1, (execution_path + "/local-checks", pull.head_sha, self.checkout(repo, remote, fetched), checks)

    def record_signals(self, execution):
        """Fold writer flaky-test signals from holds and progress notes into the ledger."""
        source = execution.get("primary_pr_url") or execution["item_id"]
        repo = execution["repository_id"]
        now = datetime.now(UTC)
        for signal in execution_signals(execution):
            urls = [url for url in signal.get("run_urls") or () if isinstance(url, str)]
            at = evidence_time(signal.get("failed_at"))
            proof = signal.get("failure_evidence")
            if (signal.get("repository") == repo and urls and isinstance(proof, str) and proof.strip()
                    and at and now - WINDOW <= at <= now):
                self.ledger.record(repo, signal["test_id"], "writer_signal", source, urls[0], at,
                                   proof=proof.strip()[:500])

    def record_runs(self, github, repo, base, pull, runs):
        """Record attributed failures and check the base tip for the same test."""
        now = datetime.now(UTC)
        for test, kind, url, at in run_evidence(runs, pull.head_sha, now):
            if kind == "passed":
                continue
            self.ledger.record(repo, test, kind, pull.url, url, at)
            if kind != "failed":
                continue
            _, results = self.base_evidence(github, repo, base, now)
            for base_test, base_kind, base_url, base_at in results:
                if base_test == test and base_kind != "passed":
                    self.ledger.record(repo, test, "base_failure" if base_kind == "failed" else base_kind,
                                       f"base:{base}", base_url, base_at)

    def base_evidence(self, github, repo, base, now):
        """Read the base tip's check runs once a pass; flaky evidence never blocks observation."""
        key = repo, base
        if key not in self.base_runs:
            try:
                tip = github.get_branch_tip(base)
                runs = github.get_commit_checks(tip, include_statuses=False, all_runs=True).check_runs
                self.base_runs[key] = tip, list(run_evidence(runs, tip, now))
            except GitHubError:
                self.base_runs[key] = None, []
        return self.base_runs[key]

    def flaky_resolutions(self, remotes):
        now = datetime.now(UTC)
        suspects = {(repo, flag_kind(repo, test)): test for repo, test in self.ledger.suspects()}
        if not suspects:
            return {}
        resolutions = {}
        # Both resolution paths require a flag in the goal; search is a superset of the exact match below.
        for execution in iter_executions(self.api.call, "closed", page_limit=None,
                                         closed_after=(now - WINDOW).isoformat(), q=FLAG_PREFIX):
            closed = evidence_time(execution.get("closed_at"))
            repo = execution["repository_id"]
            mapping = self.config.get("repositories", {}).get(repo)
            if not mapping:
                continue
            delivery = execution.get("delivery") or {}
            base = mapping["base_branch"]
            verified = execution.get("resolved_flaky_flag")
            merged = evidence_time(delivery.get("merged_at"))
            for kind in quarantine_flags(execution):
                key = repo, kind
                if key not in suspects or key in resolutions:
                    continue
                if verified == kind and closed:
                    resolutions[key] = closed.isoformat(), True
                    continue
                if (not merged or not delivery.get("merge_commit") or execution.get("outcome") != "checked_in"
                        or (execution.get("target_branch") or base) != base):
                    continue
                resolutions[key] = merged.isoformat(), False
                repository = github_repository(remotes.get(repo, ""))
                if not repository or self.backoff.get(repo, 0) > self.clock():
                    continue
                github = self.github_client(*repository.split("/"), token=self.github_token)
                tip, runs = self.base_evidence(github, repo, base, now)
                merge_commit = delivery["merge_commit"]
                try:
                    if not runs or (tip != merge_commit and not github.is_on_branch(merge_commit, tip)):
                        continue
                except GitHubError:
                    continue
                for test, verdict, url, at in runs:
                    if test == suspects[key] and at > merged:
                        self.ledger.record(repo, test, "base_pass" if verdict == "passed" else "base_failure",
                                           f"base:{tip}", url, at)
        return resolutions

    def deployment(self, github, repo, commit, name, base, previous=None):
        """Return the deployment state and any error that cut its recovery search short."""
        error = None
        result = {"commit": commit, "check_name": name, "state": self.check_state(github, commit, name)}
        if result["state"] == "pending" and previous and all(
                previous.get(key) == value for key, value in dict(result, state="failed").items()):
            result["state"] = "failed"  # A rerun in progress is not a pass.
        if result["state"] == "failed":
            # A fix or revert lands as a later commit; this commit's own check may never pass.
            try:
                recovered_by = self.recovery(github, repo, commit, name, base)
            except GitHubError as failure:
                recovered_by, error = None, failure  # Still report the known failure.
            if recovered_by:
                result.update(state="deployed", recovered_by=recovered_by)
        return result, error

    def recovery(self, github, repo, commit, name, base):
        """The newest later base-branch commit that contains this one and passes the check, or None."""
        # Failed merges in one repo share the branch's history and check reads for the pass.
        history_key = repo, base
        if history_key not in self.base_checks:
            self.base_checks[history_key] = github.get_recent_first_parents(base)[:RECOVERY_COMMITS]
        for later in self.base_checks[history_key]:
            if later == commit:
                return None
            check_key = repo, later, name
            if check_key not in self.base_checks:
                self.base_checks[check_key] = self.check_state(github, later, name)
            if self.base_checks[check_key] == "deployed":
                return later if github.is_on_branch(commit, later) else None
        return None

    @staticmethod
    def check_state(github, commit, name):
        checks = github.get_commit_checks(commit, include_statuses=False)
        runs = [run for run in checks.check_runs if run.get("name") == name]
        state = "pending"
        if runs:
            if any(not isinstance(run.get("id"), int) or run.get("head_sha") != commit
                   or not isinstance(run.get("status"), str) for run in runs):
                raise GitHubError("read deployment check", "invalid check-run response")
            latest = max(runs, key=lambda run: run["id"])
            if latest["status"] == "completed":
                if not isinstance(latest.get("conclusion"), str):
                    raise GitHubError("read deployment check", "completed check has no conclusion")
                state = "deployed" if latest["conclusion"] == "success" else "failed"
        return state

    @staticmethod
    def feedback(github, number):
        try:
            return github.get_actionable_feedback(number)
        except GitHubError as error:
            # GraphQL reports rate limits and outages without a retry hint, so back the repo off.
            if error.status is None or error.status in {403, 429} or error.status >= 500:
                raise GitHubError("read review feedback", str(error), error.status,
                                  retry_after_seconds=BACKOFF_SECONDS) from None
            raise

    def policy(self, repo, policies):
        if not self.config.get("validation_policy"):
            return None
        if repo not in policies:
            policies[repo] = load_validation_policy(Path(self.config["validation_policy"]), repo)
        return policies[repo]

    @staticmethod
    def find_pull(github, owner, branch, primary):
        pulls = github.list_matching_pull_requests(head_owner=owner, head=branch)
        if primary:
            number = int(primary.rstrip("/").rsplit("/", 1)[1])
        else:
            # The open PR, else the newest closed one.
            listed = max(pulls, key=lambda pull: (pull.state == "open", pull.number), default=None)
            number = None if listed is None else listed.number
        # The list endpoint omits merged and mergeable, so re-read the PR for exact values.
        pull = None if number is None else github.get_pull_request(number)
        return pull, sum(other.state == "open" and other.number != pull.number for other in pulls) if pull else 0

    def checkout(self, repo, remote, fetched):
        """Verify the mapped checkout's origin is the registered remote, and fetch it once a pass."""
        if repo in fetched:
            return fetched[repo]
        checkout = Path(self.config["repositories"][repo]["checkout"]).resolve()
        try:
            WorkspaceManager(checkout, remote, self.state).verify_checkout()
        except WorkspaceError as error:
            raise ReconcilerError(
                f"{checkout} is not a checkout of the registered remote for {repo}: {error}") from error
        git(checkout, "fetch", "--no-tags", "--prune", "origin")
        fetched[repo] = checkout
        self.remotes[checkout] = remote
        return checkout

    def verify_origin(self, checkout):
        """Verify the origin again before using it: earlier checks may have run for minutes."""
        try:
            WorkspaceManager(checkout, self.remotes[checkout], self.state).verify_checkout()
        except WorkspaceError as error:
            raise ReconcilerError(f"Cannot run local checks in {checkout}: {error}") from error

    def run_checks(self, checkout, head, checks):
        """Run trusted checks serially in a scratch worktree of the head. Return the failures."""
        scratch = self.state / "checks" / head[:16]
        self.remove_scratch(checkout, scratch)
        try:
            scratch.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise ReconcilerError(f"Cannot create the check scratch directory: {error}") from None
        if git(checkout, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}",
               check=False, allowed_returncodes=(0, 1)).returncode:
            self.verify_origin(checkout)
            git(checkout, "fetch", "--no-tags", "origin", head)
        try:
            self.verify_origin(checkout)
            git(checkout, "worktree", "add", "--detach", str(scratch), head)
            failures = []
            for check in checks:
                self.heartbeat()
                try:
                    with self.heartbeating():
                        outcome, reason = run_check(check, scratch)
                except CheckCommandError as error:
                    outcome, reason = PreOutcome.FAILED, str(error)
                if outcome != PreOutcome.PASSED:
                    failures.append(_clip(f"{check.policy.name}: {reason}"))
            return failures
        finally:
            self.remove_scratch(checkout, scratch)

    @staticmethod
    def remove_scratch(checkout, scratch):
        if not os.path.lexists(scratch):
            return
        if git(checkout, "worktree", "remove", "--force", str(scratch), check=False).returncode:
            shutil.rmtree(scratch, ignore_errors=True)
            git(checkout, "worktree", "prune")

    def notify_owner(self):
        if self.notify is None:
            return
        failures = []
        for flag in self.api.call("/v1/flags")["flags"]:
            key = (flag["kind"], flag["item_id"], flag["execution_id"], flag["captain_id"], flag["first_seen"])
            if not flag["notify_owner"] or key in self.notified or owner_cleanup_flag(flag):
                continue
            try:
                self.notify({"event": "flag", **flag})
            except (OSError, subprocess.SubprocessError) as error:
                # Not marked notified, so the next pass retries it; later flags are still tried.
                failures.append(str(error))
                continue
            self.notified.add(key)
        if failures:
            raise ReconcilerError(f"notify_command failed: {'; '.join(failures)}")

    def run(self, stop, interval=PASS_SECONDS, once=False, log=None):
        """Run passes while holding the state directory, so no other reconciler removes its scratch."""
        foreground_priority()
        with ExitStack() as stack:
            try:
                self.state.mkdir(parents=True, exist_ok=True)
                held = stack.enter_context(try_file_lock(self.state / STATE_LOCK))
            except OSError as error:
                raise ReconcilerError(f"Cannot lock the reconciler state directory: {error}") from None
            if not held:
                raise ReconcilerError(f"Another reconciler is using {self.state}; state lock held. "
                                      f"{holder_description(self.state)} "
                                      "Run reconcile --status from the intended client before restarting.")
            receipt = PassReceipt(self.state)
            if not once:
                try:
                    stack.enter_context(wait_file_lock(self.state / LIVE_LOCK, timeout=2))
                    self.pass_receipt = receipt
                except OSError as error:
                    raise ReconcilerError(f"Cannot publish reconciler liveness: {error}") from error
            try:
                if log is not None:
                    output = stack.enter_context(log.open("a", encoding="utf-8", buffering=1))
                    stack.enter_context(redirect_stdout(output))
                    stack.enter_context(redirect_stderr(output))
                return self._run(stop, interval, once)
            finally:
                self.pass_receipt = None

    def _run(self, stop, interval, once):
        while True:
            try:
                result = self.run_pass()
            except (APIError, ReconcilerError, GitHubError, OSError) as error:
                result = {"observed": 0, "checked": 0, "errors": [str(error)]}
            if self.pass_receipt is not None:
                self.pass_receipt.completed(success=not result["errors"])
            print_json({"at": datetime.now(UTC).isoformat(), **result}, indent=None, flush=True)
            if once or stop.wait(interval):
                return result


def command_notifier(argv):
    """Send each owner notification as one JSON event on the stdin of a trusted command."""
    if not argv:
        return None

    def notify(event):
        subprocess.run(argv, input=json.dumps(event).encode(), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=True,
                       env={key: value for key, value in os.environ.items() if key.upper() not in _HIDDEN})
    return notify


def configure_reconcile_parser(parser):
    parser.add_argument("--config", type=Path, help="reconciler configuration JSON (otherwise discover muster)")
    parser.add_argument("--state", type=Path, help="scratch directory outside every checkout")
    parser.add_argument("--home", help="existing muster directory (otherwise PHALANX_HOME or user locator)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run one pass and exit")
    mode.add_argument("--status", action="store_true", help="verify the live reconciler and its latest pass")
    mode.add_argument("--restart", action="store_true", help="restart and verify a configured Windows task")
    parser.add_argument("--log", type=Path, help="private pass log opened after acquiring the state lock")
    parser.add_argument("--since", type=timestamp, help="with --status, require a process started after this timestamp")
    parser.add_argument("--windows-task", help="with --status, also check the named Windows scheduled task")


def run_reconcile(args):
    restart = getattr(args, "restart", False)
    log = getattr(args, "log", None)
    if args.status or restart:
        state = args.state
        if state is None:
            if args.config is not None:
                raise ReconcilerError("Pass --state with an explicit --config")
            state = resolve_home(args.home) / "reconciler"
        if log is not None:
            raise ReconcilerError("--log applies only when running the reconciler")
        if restart:
            if not args.windows_task or args.since is not None:
                raise ReconcilerError("--restart requires --windows-task and sets its own cutoff")
            from .reconciler_status import restart_windows_task

            result = restart_windows_task(state.resolve(), args.windows_task)
        else:
            result = reconcile_status(state.resolve(), since=args.since, windows_task=args.windows_task)
        print_json(result)
        return 0 if result["ok"] else 1
    if args.since is not None or args.windows_task is not None:
        raise ReconcilerError("--since and --windows-task require --status")
    if args.config is None or args.home is not None:
        home, args.config = direct_config("reconciler", args.home)
        if args.state is None:
            args.state = home / "reconciler"
    if args.state is None:
        raise ReconcilerError("Pass --state with an explicit --config")
    try:
        config = load_reconciler_config(args.config)
        github_token = os.environ.get("PHALANX_GITHUB_TOKEN")
        if not github_token:
            raise ReconcilerError("Set PHALANX_GITHUB_TOKEN for the reconciler")
        runner_token = os.environ.get("PHALANX_RUNNER_TOKEN")
        if not runner_token:
            raise ReconcilerError("Set PHALANX_RUNNER_TOKEN for the reconciler")
        reconciler = Reconciler(config, args.state, APIClient(config["base_url"], runner_token),
                                github_token=github_token, notify=command_notifier(config.get("notify_command")),
                                config_path=args.config)
        result = reconciler.run(threading.Event(), once=args.once, log=log)
    except KeyboardInterrupt:
        print("reconciler stopped", file=sys.stderr)
        return 0
    except (OSError, ReconcilerError) as error:
        if log is not None:
            # Task Scheduler can discard stderr. Keep startup errors available independently
            # of the pass log, which can itself be locked or inaccessible.
            try:
                with (args.state / "reconciler-startup-errors.log").open("a", encoding="utf-8") as output:
                    print(f"{datetime.now(UTC).isoformat()} {error}", file=output)
            except OSError as diagnostic_error:
                print(f"Cannot record reconciler startup error: {diagnostic_error}", file=sys.stderr)
        raise
    return 1 if result["errors"] else 0
