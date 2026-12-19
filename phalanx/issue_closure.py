"""Close only the authorized source issue of a verified, full delivery."""

from datetime import UTC, datetime, timedelta
import re

from .cli_errors import GitHubError, ReconcilerError
from .github import GITHUB_TIMEOUT_SECONDS
from .issue_snapshot import read_issue_snapshot


def delivered_issue_snapshot(message, repository, number):
    _, separator, tail = "\n".join(message.splitlines()).rstrip("\n").rpartition("\n\n")
    lines = tail.splitlines()
    if not separator or not all(re.fullmatch(r"[A-Za-z0-9-]+: \S.*", line) for line in lines):
        return None
    scope = [line.casefold() for line in lines if line.casefold().startswith("phalanx-full-delivery:")]
    snapshots = [line for line in lines if line.casefold().startswith("phalanx-issue-snapshot:")]
    if scope == [f"phalanx-full-delivery: {repository.casefold()}#{number}"] and len(snapshots) == 1:
        match = re.fullmatch(r"Phalanx-Issue-Snapshot: ([0-9a-f]{64})", snapshots[0], re.IGNORECASE)
        if match:
            return match[1].lower()
    return None


def close_delivered_issue(github, job, comment_reservation):
    issue, output = job["source_issue"], job["pull"]
    repository, number = issue["repository"], issue["number"]
    prefix = f"https://github.com/{repository}/pull/"
    url = output["url"]
    if repository.casefold() != github.repository.casefold() or not url.casefold().startswith(prefix.casefold()):
        raise ReconcilerError("Issue closure and delivered PR must belong to the registered repository")
    pull = github.get_pull_request(int(url[len(prefix):]))
    if (pull.url.casefold() != url.casefold() or not pull.merged or pull.state != "closed" or pull.draft
            or pull.merge_commit_sha != output["merge_commit"] or pull.head_sha != output["revision"]["head"]
            or job["target_branch"] and pull.base_ref != job["target_branch"]):
        raise ReconcilerError("GitHub did not confirm the delivered primary PR merge")
    if not pull.merged_at:
        raise ReconcilerError("GitHub did not provide the primary PR merge time")
    merged_at = datetime.fromisoformat(pull.merged_at)
    if (merged_at.tzinfo is None
            or output["merged_at"] and merged_at != datetime.fromisoformat(output["merged_at"])):
        raise ReconcilerError("GitHub merge time does not match the verified delivery")

    expires = datetime.fromisoformat(job["expires_at"])

    def require_live_claim():
        if datetime.now(UTC) + timedelta(seconds=GITHUB_TIMEOUT_SECONDS) >= expires:
            raise ReconcilerError("Source issue closure claim has insufficient time for the GitHub write")

    def protected_state(expected_snapshot):
        before = github.issue_state(number)
        if before[0] == "closed":
            return "already_closed", "Source issue was already closed"
        if github.issue_reopened_since(number, merged_at):
            return "skipped", "Source issue was reopened at or after the primary PR merge"
        actual_snapshot = read_issue_snapshot(github, number, delivery_comment=comment)["fingerprint"]
        after = github.issue_state(number)
        if after[0] == "closed":
            return "already_closed", "Source issue was already closed"
        if before != after:
            raise ReconcilerError("Source issue changed while its history was read; retry before closing")
        if actual_snapshot != expected_snapshot:
            return "skipped", "Source issue content changed after the writer's snapshot; left open for review"
        return None

    comment = f"Delivered by {url} (verified Phalanx check-in)."
    try:
        message = github.get_commit_message(pull.head_sha)
        expected_snapshot = delivered_issue_snapshot(message, repository, number)
        if not expected_snapshot:
            return "skipped", "Merged PR head does not declare full delivery of an exact source issue snapshot"
        protected = protected_state(expected_snapshot)
        if protected:
            return protected
        if not any(existing.body == comment for existing in github.issue_comments(number, since=merged_at, page_limit=5)):
            reservation = comment_reservation(True)
            if not reservation["reserved"]:
                return "skipped", "A prior PR-linked comment attempt could not be confirmed; not posting again"
            expires = datetime.fromisoformat(reservation["expires_at"])
            require_live_claim()
            try:
                github.add_issue_comment(number, comment)
            except GitHubError as error:
                # A throttle rejected the POST; timeouts and server errors might have applied it.
                if error.status == 429 or (error.status == 403 and error.retry_after_seconds is not None):
                    comment_reservation(False)
                raise
        # End on a fresh state read, not a potentially long history scan.
        protected = protected_state(expected_snapshot)
        if protected:
            return protected
        require_live_claim()
        github.close_issue(number)
    except GitHubError as error:
        if error.status in {403, 404, 410} and error.retry_after_seconds is None:
            return "skipped", f"Existing GitHub credential could not reconcile the source issue: {error}"
        raise
    return "closed", "Source issue closed with a comment linking the merged PR"
