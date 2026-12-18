"""Close only the authorized source issue of a verified, full delivery."""

from datetime import UTC, datetime
import re

from .cli_errors import GitHubError, ReconcilerError


def delivery_scope(body, repository, number):
    qualified = re.escape(f"{repository}#{number}")
    reference = rf"(?:{qualified}|#{number})"
    full = re.compile(rf"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+{reference}[.]?", re.I)
    partial = re.compile(rf"(?:part of|refs):?\s+{reference}[.]?", re.I)
    marker = f"<!-- phalanx:full-delivery {repository}#{number} -->".casefold()
    found_full, fence, end_html = False, None, None
    for line in body.splitlines():
        text = line.strip()
        if fence:
            if re.fullmatch(re.escape(fence[0]) + "{%d,}" % len(fence), text):
                fence = None
            continue
        if end_html:
            if end_html in text.casefold():
                end_html = None
            continue
        if len(line) - len(line.lstrip(" ")) >= 4 or line.startswith("\t"):
            continue
        opener = re.match(r"`{3,}|~{3,}", text)
        if opener:
            fence = opener[0]
        elif partial.fullmatch(text):
            return "partial"
        elif line == line.lstrip() and (text.casefold() == marker or full.fullmatch(text)):
            found_full = True
        else:
            html = re.search(r"<!--|<(pre|code|script|style)(?:\s|>)", text, re.I)
            if html:
                end = "-->" if html[1] is None else f"</{html[1].lower()}>"
                if end not in text[html.end():].casefold() and not text.casefold().endswith(end):
                    end_html = end
    return "full" if found_full else None


def close_delivered_issue(github, job):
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
    scope = delivery_scope(pull.body, repository, number)
    if scope != "full":
        return "skipped", ("Primary PR is a partial delivery" if scope == "partial"
                           else "Primary PR does not declare full delivery of this issue")
    if not pull.merged_at:
        raise ReconcilerError("GitHub did not provide the primary PR merge time")
    merged_at = datetime.fromisoformat(pull.merged_at)
    if (merged_at.tzinfo is None
            or output["merged_at"] and merged_at != datetime.fromisoformat(output["merged_at"])):
        raise ReconcilerError("GitHub merge time does not match the verified delivery")

    expires = datetime.fromisoformat(job["expires_at"])

    def require_live_claim():
        if datetime.now(UTC) >= expires:
            raise ReconcilerError("Source issue closure claim expired before the GitHub write")

    def protected_state():
        if github.issue_state(number) == "closed":
            return "already_closed", "Source issue was already closed"
        if github.issue_reopened_since(number, merged_at):
            return "skipped", "Source issue was reopened at or after the primary PR merge"
        return None

    try:
        protected = protected_state()
        if protected:
            return protected
        comment = f"Delivered by {url} (verified Phalanx check-in)."
        if not any(existing.body == comment for existing in github.issue_comments(number, since=merged_at, page_limit=5)):
            require_live_claim()
            github.add_issue_comment(number, comment)
        # Re-read immediately before the write; GitHub does not support conditional issue PATCHes.
        protected = protected_state()
        if protected:
            return protected
        require_live_claim()
        github.close_issue(number)
    except GitHubError as error:
        if error.status in {403, 404, 410} and error.retry_after_seconds is None:
            return "skipped", f"Existing GitHub credential could not reconcile the source issue: {error}"
        raise
    return "closed", "Source issue closed with a comment linking the merged PR"
