# ChatGPT dispatch

File and answer Phalanx work from ChatGPT (including on a phone) through a custom GPT
Action. The GPT signs you in with Google; Phalanx verifies each Google access token and
grants it only the intake role: list repositories, create and read items, read the owner
inbox and answer waiting questions. It can never change settings, steer, cancel, manage
writers or use any other owner power; see [how tokens are checked](#how-tokens-are-checked).

The feature is off unless both server settings below are set.

## 1. Create a Google OAuth client

1. In the Google Cloud console for the project, use the existing OAuth consent screen
   ([Google sign-in](google-sign-in.md) step 1; scopes `openid` and `email` only).
2. Create a separate OAuth client ID of type **Web application** for the GPT. Leave its
   redirect URIs empty for now; ChatGPT shows the one to add in step 3.
3. Keep the client secret for the GPT configuration only. Phalanx needs just the client ID.

A separate client keeps the GPT's tokens distinct from dashboard sign-in and lets you revoke
it on its own.

## 2. Configure the server

| Setting | Value |
| --- | --- |
| `PHALANX_GOOGLE_INTAKE_CLIENT_ID` | The GPT client's ID. Tokens issued to any other client, including the dashboard's, are refused. |
| `PHALANX_GOOGLE_INTAKE_EMAILS` | Comma-separated verified Google accounts allowed to dispatch, each optionally pinned as `email=subject` like [owner emails](google-sign-in.md). |

Setting only one fails startup. On Cloud Run, configure the service once; the [deploy
pipeline](deployment.md#automatic-cloud-run-deployment) keeps existing settings. Because the
email list contains commas, put the values in a gcloud flags file outside the repository,
for example `intake-env.yaml`:

```yaml
--update-env-vars:
  PHALANX_GOOGLE_INTAKE_CLIENT_ID: <client-id>
  PHALANX_GOOGLE_INTAKE_EMAILS: <owner@example.com>,<other@example.com>
```

Then run the same command in PowerShell or a POSIX shell:

```sh
gcloud run services update <service> --region <region> --flags-file intake-env.yaml
```

Avoid gcloud's `^;^` custom-delimiter syntax here: on Windows `gcloud.cmd` passes arguments
through `cmd.exe`, which strips the `^` characters and corrupts the values.

Either value may come from Secret Manager with `--update-secrets` instead. Never put
identities or secrets in the repository. Local servers set the same variables in the
supervisor environment.

## 3. Create the GPT Action

1. In ChatGPT, create a GPT and add an action. Import the schema from
   `https://<host>/openapi-chatgpt.json`. It is the intake subset of `/openapi.json`, with
   the server URL, descriptions and these operation IDs: `listRepositories`, `createItem`,
   `getItem`, `getOwnerInbox` and `replyToItem`.
2. Set **Authentication** to **OAuth**:

   | Field | Value |
   | --- | --- |
   | Client ID / Client Secret | The GPT client from step 1 |
   | Authorization URL | `https://accounts.google.com/o/oauth2/v2/auth` |
   | Token URL | `https://oauth2.googleapis.com/token` |
   | Scope | `openid email` |
   | Token exchange method | Default (POST request) |

3. Save, then add the callback URL ChatGPT displays as an authorized redirect URI on the
   Google client.
4. Optionally instruct the GPT to call `listRepositories` before `createItem`, and to use
   `getOwnerInbox` to find the `expected_version` before `replyToItem`.

## 4. Check it

- Ask the GPT to list repositories and file a small item; it signs you in with Google the
  first time. The item's history records `actor` as `google:<email>`.
- A Google account that is not allowlisted gets 403; a token for another client gets 401.

## How tokens are checked

Only `GET /v1/repositories`, `POST /v1/items`, `GET /v1/items/{item_id}`,
`GET /v1/owner/inbox` and `POST /v1/items/{item_id}/executions/{execution_id}/reply`
accept a Google token. Owner, runner and writer tokens are checked first and behave as
before; other routes never contact Google and answer 401.

- Phalanx sends the token in a POST body to Google's `tokeninfo` endpoint and requires
  `aud` (and `azp`, when present) to equal the configured client ID, an unexpired token,
  a verified allowlisted email and any `email=subject` pin to match.
- Results are cached by the token's SHA-256, never the token: successes for at most five
  minutes (never past expiry), refusals for one minute. The allowlist is rechecked on every
  request, so removing an email takes effect at once; a revoked token stops working within
  five minutes.
- Invalid, expired and wrong-client tokens get 401 `Valid bearer token required`; an
  account that is not allowed gets 403 `Account not authorized`; a Google outage gets 503
  `Token verification unavailable` with `Retry-After` and is not cached.
- The history records `actor` as `google:<email>` on intake and replies. Replies answer
  as the owner; `answered_by: captain` gets 403.
- GPT Actions cannot send `Idempotency-Key`. A reply without one uses a key derived from
  the account, route and body, so an identical retry replays the first answer. A retried
  `createItem` can file a duplicate, so check `getItem` or the board before resending one
  that may have succeeded.