# Google sign-in for Scribe

Scribe can sign the owner in with a Google account instead of a pasted owner token. It is
off unless all five server settings below are present; partial configuration fails startup.
Captain, writer, reconciler and CLI bearer authentication is unchanged, and the owner-token
form stays available as a fallback.

1. In the Google Cloud console for the project, configure the OAuth consent screen
   (internal or external; scopes `openid` and `email` only).
2. Create an OAuth client ID of type **Web application**. Add exactly one authorized redirect
   URI: the public Scribe origin plus `/operator/auth/google/callback`, for example
   `https://phalanx-api-<hash>.<region>.run.app/operator/auth/google/callback`. No JavaScript
   origins are needed.
3. Store the client secret and a new random session secret (at least 32 URL-safe characters,
   for example `python -c "import secrets; print(secrets.token_urlsafe(48))"`) in Secret
   Manager, and grant the Cloud Run runtime account `roles/secretmanager.secretAccessor` on both.
4. Configure the service. For the Cloud Run [deploy pipeline](deployment.md#automatic-cloud-run-deployment),
   set the [declared Google sign-in variables](deployment.md#declared-google-sign-in-settings)
   (at least `PHALANX_DEPLOY_GOOGLE_CLIENT_ID` and `PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS`;
   the secrets above default to `phalanx-google-client-secret` and `phalanx-session-secret`)
   and the next deploy applies them. Never put the secret values in GitHub. Without the
   pipeline, or to configure it once by hand while those variables stay unset (the pipeline
   refuses other configuration drift in its own deploys and keeps what the service has):

   ```powershell
   gcloud run services update <service> --region <region> `
     --update-env-vars "PHALANX_GOOGLE_CLIENT_ID=<client-id>,PHALANX_GOOGLE_REDIRECT_URL=https://<host>/operator/auth/google/callback,PHALANX_GOOGLE_ALLOWED_EMAILS=<owner@example.com>" `
     --update-secrets "PHALANX_GOOGLE_CLIENT_SECRET=<client-secret-name>:latest,PHALANX_SESSION_SECRET=<session-secret-name>:latest"
   ```

   Use a `^;^` delimiter prefix if you list several comma-separated allowed emails.
   Local servers set the same variables in the supervisor environment; a loopback
   `http://127.0.0.1:<port>/operator/auth/google/callback` redirect is accepted.
5. Open `/operator/`, choose **Sign in with Google**, and confirm an allowlisted account
   reaches the board and another account is refused.

Sessions are HMAC-signed with `PHALANX_SESSION_SECRET` and carry no data beyond the email
and expiry; they need no database and work across instances. Each request rechecks the
allowlist, so removing an email ends its sessions immediately; rotating the session secret
ends all sessions. Sessions last 12 hours. The ID token comes directly from Google's token
endpoint over TLS, which OpenID Connect Core 3.1.3.7 accepts in place of signature checks;
issuer, audience, expiry, nonce and `email_verified` are validated. To disable Google
sign-in, unset the pipeline variables (if used), then remove all five settings from the service.
