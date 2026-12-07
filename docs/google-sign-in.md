# Google sign-in for Scribe

Scribe can sign the owner in with a Google account instead of a pasted owner token. It is
off unless all five server settings below are present; partial configuration fails startup.
Captain, writer, reconciler and CLI bearer authentication is unchanged, and the owner-token
form stays available as a fallback.

1. In the Google Cloud console for the project, configure the OAuth consent screen
   (internal or external; scopes `openid` and `email` only).
2. Create an OAuth client ID of type **Web application**. Add exactly one authorized redirect
   URI: the public Scribe origin plus `/operator/auth/google/callback`, for example
   `https://phalanx-api-<hash>.<region>.run.app/operator/auth/google/callback`, or your
   [custom domain](cloud-run-bootstrap.md#custom-domain). No JavaScript origins are needed. Sign-in
   started on any other host redirects to this origin first, and behind a TLS-terminating
   proxy such as Cloud Run browser writes are accepted only from it, so use the dashboard there.
3. Store the client secret and a new random session secret (at least 32 URL-safe characters,
   for example `python -c "import secrets; print(secrets.token_urlsafe(48))"`) in Secret
   Manager, and grant the Cloud Run runtime account `roles/secretmanager.secretAccessor` on both.
4. Configure the service. With the Cloud Run [deploy pipeline](deployment.md#automatic-cloud-run-deployment),
   set the [pipeline variables](#deploy-pipeline-settings) and the next deploy applies them;
   never put the secret values in GitHub. Otherwise, or while those variables stay unset
   (the pipeline then refuses configuration drift in its own deploys and keeps what the
   service has), configure it once by hand:

   ```powershell
   gcloud run services update <service> --region <region> `
     --update-env-vars "PHALANX_GOOGLE_CLIENT_ID=<client-id>,PHALANX_GOOGLE_REDIRECT_URL=https://<host>/operator/auth/google/callback,PHALANX_GOOGLE_ALLOWED_EMAILS=<owner@example.com>" `
     --update-secrets "PHALANX_GOOGLE_CLIENT_SECRET=<client-secret-name>:latest,PHALANX_SESSION_SECRET=<session-secret-name>:latest"
   ```

   To list several comma-separated allowed emails, pass the environment variables in a
   [gcloud flags file](chatgpt-dispatch.md#2-configure-the-server) instead; gcloud's `^;^`
   delimiter syntax breaks on Windows.
   Local servers set the same variables in the supervisor environment; a loopback
   `http://127.0.0.1:<port>/operator/auth/google/callback` redirect is accepted.
5. Open `/operator/`, choose **Sign in with Google**, and confirm an allowlisted account
   reaches the board and another account is refused.
6. Pin each allowlisted account to its Google subject: read `subject` from
   `/operator/auth/session` while signed in, then change its allowlist entry to
   `email=subject` (for example `owner@example.com=110169484474386276334`). A pinned email
   accepts only that Google account on every instance and across restarts, so a recreated or
   reassigned account with the same address is refused.

Sessions are HMAC-signed with `PHALANX_SESSION_SECRET` and carry no data beyond the email,
Google subject (`sub`) and expiry; they need no database and work across instances. Each
request rechecks the allowlist, so removing an email ends its sessions immediately; rotating
the session secret ends all sessions. Sign-ins and sessions whose subject differs from an
email's pin are refused. An unpinned email is bound only in memory to the first verified
subject each server process sees for it, which protects a running process but is relearned
after every restart and separately on each instance; pin accounts for durable protection.
Sessions last 12 hours in an HttpOnly, Secure, SameSite=Strict cookie that scripts
cannot read; nothing is kept in browser storage, and the session authorizes only browser
requests. The ID token comes directly from Google's token
endpoint over TLS, which OpenID Connect Core 3.1.3.7 accepts in place of signature checks;
issuer, audience, expiry, nonce, `sub` and `email_verified` are validated. To disable Google
sign-in, unset the pipeline variables (if used), then remove all five settings from the service.

## Read-only viewers

Optionally set `PHALANX_GOOGLE_VIEWER_EMAILS` to comma-separated Google accounts that may
see the board but not operate it. It uses the same `email` or pinned `email=subject` entries
as the owner allowlist (pin viewers too), requires the five settings above, and must not
repeat an owner email; any violation fails startup. A viewer session gets the `viewer` role:
it reads the board, flags, Captains and stored reports, while every owner write, intake,
settings change, scout decision and owner-only read such as `/v1/owner/status` returns 403.
Scribe shows viewers a read-only board without the create, settings or scout decision
controls. `/operator/auth/session` reports the `role`. Each request rechecks both lists, so
moving an email between them or removing it takes effect at once.

The deploy pipeline does not manage this setting. Its `--update-env-vars` deploys keep a
value set on the service by hand, for example with a flags file `viewers.yaml` kept outside
the repository:

```yaml
--update-env-vars:
  PHALANX_GOOGLE_VIEWER_EMAILS: viewer@example.com=<subject>,other@example.com
```

```sh
gcloud run services update <service> --region <region> --flags-file viewers.yaml
```

Viewers partially mitigate the risk of handing out owner access just to share visibility;
anyone in the owner allowlist still acts as the owner.

## Deploy pipeline settings

The [deploy pipeline](deployment.md#automatic-cloud-run-deployment) manages these settings
when repository variables declare them. With all of them unset it leaves whatever the
service has, as before.

| Variable | Server setting |
| --- | --- |
| `PHALANX_DEPLOY_GOOGLE_CLIENT_ID` (required) | `PHALANX_GOOGLE_CLIENT_ID` |
| `PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS` (required, comma-separated `email` or pinned `email=subject` entries) | `PHALANX_GOOGLE_ALLOWED_EMAILS` |
| `PHALANX_DEPLOY_GOOGLE_REDIRECT_URL` (default: the service URL plus `/operator/auth/google/callback`) | `PHALANX_GOOGLE_REDIRECT_URL` |
| `PHALANX_DEPLOY_GOOGLE_CLIENT_SECRET_NAME` (default `phalanx-google-client-secret`) | `PHALANX_GOOGLE_CLIENT_SECRET` from that Secret Manager secret, version `latest` |
| `PHALANX_DEPLOY_SESSION_SECRET_NAME` (default `phalanx-session-secret`) | `PHALANX_SESSION_SECRET` from that Secret Manager secret, version `latest` |

Setting any of them without both required variables, an invalid email list, a non-https
redirect or a secret-name variable that is not a Secret Manager name stops the deploy
before it builds. Values go to `--update-env-vars` and secrets to `--update-secrets`
references, so secret values never reach GitHub. The configuration check then requires
the new revision to equal the previous one with exactly these five settings applied; any
other difference is still refused. Unsetting the variables stops managing sign-in; the
service keeps its last settings until an operator removes them.
