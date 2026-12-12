from phalanx.github import PullRequest


BASE = "b" * 40


def pull_request(head, branch, *, state="open", draft=False, merged=False, mergeable=True):
    return PullRequest(7, "PR_7", "https://github.com/example/repo/pull/7", state, draft, merged, head,
                       branch, "example", "example/repo", BASE, "main", "example/repo", None, mergeable)


class FakeGitHub:
    def __init__(self, pulls=(), error=None, feedback_error=None, parents=(), on_branch=False, listed=None):
        self.pulls = pulls
        # What the list endpoint returns, if it differs from the exact PRs.
        self.listed = pulls if listed is None else listed
        self.error = error
        self.feedback_error = feedback_error
        self.parents = parents
        self.on_branch = on_branch

    def get_commit_parents(self, sha):
        return self.parents

    def is_on_branch(self, sha, branch):
        return self.on_branch and branch == "main"

    def get_pull_request(self, number):
        if self.error:
            raise self.error
        return next(pull for pull in self.pulls if pull.number == number)

    def list_matching_pull_requests(self, *, head_owner, head):
        return tuple(pull for pull in self.listed if pull.head_ref == head)

    def get_actionable_feedback(self, number):
        if self.feedback_error:
            raise self.feedback_error
        return (("THREAD", "alice on app.py: rename this"),)
