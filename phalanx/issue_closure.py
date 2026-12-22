"""Close only the authorized source issue of a verified, full delivery."""

from datetime import UTC, datetime, timedelta
import re

from .cli_errors import GitHubError, ReconcilerError
from .git import git_text
from .github import GITHUB_TIMEOUT_SECONDS
from .issue_snapshot import read_issue_snapshot


DELIVERY_KEY = "phalanx-full-delivery"
SNAPSHOT_KEY = "phalanx-issue-snapshot"
SPLIT_FOOTER_KEYS = {DELIVERY_KEY, SNAPSHOT_KEY, "co-authored-by", "signed-off-by"}


def delivered_issue_snapshot(message, repository, number, *, error=ReconcilerError):
    paragraphs = re.split(r"\n(?:[ \t]*\n)+", message.replace("\r\n", "\n").rstrip("\n \t"))
    footer = []
    # Git parses only the final block. Join earlier paragraphs only for known split
    # footers, so a body heading such as "Example:" cannot turn into delivery evidence.
    for paragraph in reversed(paragraphs[1:]):
        lines = paragraph.split("\n")
        refs = re.fullmatch(r"Refs [\w.-]+/[\w.-]+#[0-9]+[ \t]*", lines[0], re.IGNORECASE)
        if refs:
            lines = lines[1:]
        if not lines or not re.fullmatch(r"[A-Za-z0-9-]+[ \t]*:.*", lines[0]):
            break
        if any(not re.fullmatch(r"(?:[A-Za-z0-9-]+[ \t]*:|[ \t]).*", line) for line in lines[1:]):
            break
        if footer and not refs and any(
                line.partition(":")[0].rstrip().lower() not in SPLIT_FOOTER_KEYS
                for line in lines if not line.startswith((" ", "\t"))):
            break
        footer.append("\n".join(lines))
        if refs:
            break
    if not footer:
        return None
    normalized = "\n\n".join([*paragraphs[:-len(footer)], "\n".join(reversed(footer))])
    parsed = git_text(None, "-c", "trailer.separators=:", "interpret-trailers", "--parse", "--no-divider",
                      stdin=normalized + "\n", error=error)
    fields = {DELIVERY_KEY: [], SNAPSHOT_KEY: []}
    for line in parsed.split("\n"):
        key, _, value = line.partition(": ")
        if key.casefold() in fields:
            fields[key.casefold()].append(value)
    scope, snapshots = fields[DELIVERY_KEY], fields[SNAPSHOT_KEY]
    if ([value.casefold() for value in scope] == [f"{repository.casefold()}#{number}"]
            and len(snapshots) == 1 and re.fullmatch(r"[0-9a-fA-F]{64}", snapshots[0])):
        return snapshots[0].lower()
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
