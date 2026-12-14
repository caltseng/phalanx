# ChatGPT dispatch

File and answer Phalanx work from ChatGPT (including on a phone) through a custom MCP
plugin. Phalanx serves a remote [MCP](https://modelcontextprotocol.io) endpoint at
`https://<host>/mcp` (streamable HTTP, JSON responses). ChatGPT signs you in with Google;
Phalanx verifies each Google access token and grants it only the intake role: list
repositories, create and read items, read the owner inbox and answer waiting questions. It
can never change settings, steer, cancel, manage writers or use any other owner power; see
[how tokens are checked](#how-tokens-are-checked).

The feature is off unless both server settings below are set.

## 1. Create a Google OAuth client

1. In the Google Cloud console for the project, use the existing OAuth consent screen
   ([Google sign-in](google-sign-in.md) step 1; scopes `openid` and `email` only).
2. Create a separate OAuth client ID of type **Web application** for ChatGPT, or reuse the
   intake client you already have. Add ChatGPT's OAuth callback as an authorized redirect
   URI (step 3 shows where to find it).
3. Keep the client secret for the ChatGPT plugin configuration only. Phalanx needs just the
   client ID.

A separate client keeps ChatGPT's tokens distinct from dashboard sign-in and lets you revoke
it on its own.

## 2. Configure the server

| Setting | Value |
| --- | --- |
| `PHALANX_GOOGLE_INTAKE_CLIENT_ID` | The ChatGPT client's ID. Tokens issued to any other client, including the dashboard's, are refused. |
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

## 3. Add the MCP plugin in ChatGPT

1. In ChatGPT, open **Plugins**, choose **Add**, then **Add custom MCP server**.
2. Enter a name (for example `Phalanx`) and the server URL `https://<host>/mcp`. When
   [Google sign-in](google-sign-in.md) is configured, use its public origin as `<host>`:
   the metadata below names that origin's `/mcp` as the resource.
3. Choose **OAuth** authentication and, under its advanced settings, enter the client ID and
   client secret from step 1 manually. Google does not support dynamic client registration.
   ChatGPT discovers the rest from the server:
   - An unauthenticated request to `/mcp` answers 401 with
     `WWW-Authenticate: Bearer resource_metadata="https://<host>/.well-known/oauth-protected-resource/mcp", scope="openid email"`.
   - That protected-resource metadata ([RFC 9728](https://www.rfc-editor.org/rfc/rfc9728),
     also at `/.well-known/oauth-protected-resource`) names `https://accounts.google.com`
     as the authorization server and `openid email` as the scopes.
   - ChatGPT reads Google's endpoints from its OpenID configuration.
4. Add the OAuth callback ChatGPT shows (currently
   `https://chatgpt.com/connector_platform_oauth_redirect`) as an authorized redirect URI on
   the Google client, then connect and sign in with an allowlisted Google account.

The plugin lists five tools: `listRepositories`, `createItem`, `getItem`, `getOwnerInbox`
and `replyToItem`. Each is served by the matching intake route below with the same
validation, limits and responses. `createItem` and `replyToItem` also accept an optional
`idempotency_key`, sent as the route's `Idempotency-Key` header.

## 4. Check it

- Ask ChatGPT to list Phalanx repositories and file a small item; it signs you in with
  Google the first time. The item's history records `actor` as `google:<email>`.
- A Google account that is not allowlisted gets 403; a token for another client gets 401.

## How tokens are checked

Only `POST /mcp` and the routes its tools call accept a Google token: `GET /v1/repositories`,
`POST /v1/items`, `GET /v1/items/{item_id}`, `GET /v1/owner/inbox` and
`POST /v1/items/{item_id}/executions/{execution_id}/reply`. Owner, runner and writer tokens
are checked first and behave as before; other routes never contact Google and answer 401.

- Phalanx sends the token in a POST body to Google's `tokeninfo` endpoint and requires
  `aud` (and `azp`, when present) to equal the configured client ID, an unexpired token,
  a verified allowlisted email and any `email=subject` pin to match.
- Results are cached by the token's SHA-256, never the token: successes for at most five
  minutes (never past expiry), refusals for one minute. The allowlist is rechecked on every
  request, so removing an email takes effect at once; a revoked token stops working within
  five minutes.
- Invalid, expired and wrong-client tokens get 401 `Valid bearer token required` (on `/mcp`
  with the `resource_metadata` challenge above); an account that is not allowed gets 403
  `Account not authorized`; a Google outage gets 503 `Token verification unavailable` with
  `Retry-After` and is not cached.
- A tool call re-sends the caller's own token to its route. For verified Google intake
  callers, the route rechecks Google authorization (normally a cache hit) without repeating
  the writer lookup already performed by `/mcp`. Tool arguments only fill that route's
  path, query and body; an identifier that would reach another route is refused. A failed
  route answers the tool call with `isError` and its HTTP status and body.
- The history records `actor` as `google:<email>` on intake and replies. Replies answer
  as the owner; `answered_by: captain` gets 403.
- A Google-token reply without `Idempotency-Key` uses a key derived from the account, route
  and body, so an identical retry replays the first answer. A retried `createItem` without
  `idempotency_key` can file a duplicate, so check `getItem` or the board before resending
  one that may have succeeded.
