from secrets import token_urlsafe

from test_bootstrap import digest


class WriterFixture:
    def registration(self, row, token, **fields):
        return {"expected_version": row.get("execution", row)["version"],
                "captain_id": self.captain["id"], "runtime": "native",
                "nonce": token_urlsafe(16), "token_digest": digest(token), **fields}

    def submit(self, token, binding, **fields):
        body = {"attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
                "expected_version": binding["version"], "outcome": "succeeded", **fields}
        status, response = self.request(
            f"/v1/items/{binding['item_id']}/executions/{binding['id']}/result", token, body)
        self.assertEqual(status, 200, response)
        return response
