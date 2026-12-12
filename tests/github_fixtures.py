import json

from phalanx.github import HTTPResponse


HEAD = "a" * 40
BASE = "b" * 40
MERGE = "c" * 40
API = "https://api.github.com"


def response(data, *, status=200, next_url=None):
    headers = {"link": f'<{next_url}>; rel="next"'} if next_url else {}
    return HTTPResponse(status, headers, json.dumps(data).encode())


def pull(number=7, *, head="phalanx/topic", base="main", draft=True, merged=False):
    return {
        "number": number,
        "node_id": f"PR_{number}",
        "html_url": f"https://github.com/owner/repo/pull/{number}",
        "state": "closed" if merged else "open",
        "draft": draft,
        "merged": merged,
        "head": {
            "ref": head, "sha": HEAD, "user": {"login": "Owner"},
            "repo": {"full_name": "Owner/SourceFork"},
        },
        "base": {"ref": base, "sha": BASE, "repo": {"full_name": "Owner/Repo"}},
        "mergeable": None,
        "merge_commit_sha": MERGE if merged else None,
    }
