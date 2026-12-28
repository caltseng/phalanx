from datetime import UTC, datetime
from secrets import token_urlsafe

from phalanx.transitions import item_branch

from fixtures import OWNER, RUNNER, SharedServerFixture, WriterFixture


HEAD, OTHER, BASE, MERGE = "a" * 40, "b" * 40, "c" * 40, "d" * 40
PR_URL = "https://github.com/e/r/pull/7"


class WriterBase(WriterFixture, SharedServerFixture):
    # Runtime adapter fixtures override these to rerun the shared stage and recovery contract.
    RUNTIME = "any-runtime"
    CAPTAIN_SESSION = "chat-1"

    def setUp(self):
        super().setUp()
        self.assertEqual(self.request("/v1/repositories", OWNER, {"id": "repo", "remote": "https://github.com/e/r.git"})[0], 200)
        self.captain = self.ok("/v1/captains", RUNNER, {
            "session_ref": self.CAPTAIN_SESSION, "charter_revision": "c1",
            "pickup": {"repositories": {"repo": None}}}, 201)

    def ok(self, path, token, body=None, code=200, **options):
        status, response = self.request(path, token, body, **options)
        self.assertEqual(status, code, response)
        return response

    def item(self):
        item = self.ok("/v1/items", OWNER, {"repository_id": "repo", "goal": "Write it", "target": "report"}, 201)
        return item["id"], item["execution"]["id"]


    def version(self, item_id):
        return self.ok(f"/v1/items/{item_id}", OWNER)["execution"]["version"]

    def register(self, item_id, execution_id, *, token=None, nonce=None, captain=None, code=200, **fields):
        token = token or token_urlsafe(32)
        body = self.registration(
            {"version": self.version(item_id)}, token, **{
                "captain_id": captain or self.captain["id"], "runtime": self.RUNTIME,
                "nonce": nonce or token_urlsafe(16), **fields})
        response = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/writer", RUNNER, body, code)
        return response, token, body

    def pr_item(self, target, **fields):
        item = self.ok("/v1/items", OWNER, {"repository_id": "repo", "goal": "Fix it", "target": target,
                                             **fields}, 201)
        return item["id"], item["execution"]["id"]

    def capacity(self, token, phase, head=HEAD):
        current = self.ok("/v1/writer", token)
        return self.ok("/v1/writer/capacity", token, {
            "phase": phase, "expected_revision": current["writer"]["capacity_revision"],
            **({"handoff_head": head} if phase == "delivering" else {})})

    def withdraw_binding(self, binding):
        return self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/writer/withdraw",
                       RUNNER, {"captain_id": binding["writer"]["captain_id"],
                                "writer_id": binding["writer"]["id"], "reason": "never launched"})

    def publish(self, target, **fields):
        """Carry a writer-bound PR item through development and self-review to publication."""
        item_id, execution_id = self.pr_item(target, **fields)
        binding, token, _ = self.register(item_id, execution_id)
        binding = self.submit(token, binding, candidate=HEAD)
        self.assertEqual((binding["state"]["stage"], binding["state"]["status"]), ("self_review", "running"))
        binding = self.submit(token, binding, reviewed_candidate=HEAD)
        self.assertEqual((binding["state"]["stage"], binding["state"]["status"]), ("publication", "running"))
        return binding, token

    def observe(self, binding, code=200, *, checks="satisfied", **pull):
        pull = {"number": 7, "state": "open", "merged": False, "draft": False,
                "head_ref": item_branch(binding["item_id"]), "head_sha": HEAD, "base_ref": "main",
                "base_sha": BASE, "mergeable": True, **pull}
        body = {"observed_at": datetime.now(UTC).isoformat(), "pr": pull, "target_base": "main",
                **({"checks": checks} if pull["state"] == "open" else {})}
        self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/github-observation", RUNNER,
                body, code)
        return self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"]

    def steer(self, binding, target, code=200, **fields):
        response = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}", OWNER,
                           {"expected_version": binding["version"], "target": target, **fields},
                           code, method="PATCH")
        if code == 200:
            response["execution"]["item_id"] = binding["item_id"]
        return response
