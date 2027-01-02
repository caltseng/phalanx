# Run your own Phalanx

Phalanx carries no personal defaults: every identity, credential, path and repository
mapping comes from the operator. This checklist lists each per-owner value a new
self-hoster supplies. Follow [Install Phalanx](install.md) for the steps; use this page to
confirm nothing is left at a template placeholder or borrowed from another installation.

Keep every value private: record paths and where credentials are stored in a private
runbook outside the repository, and never commit tokens, `private.env` or secrets.

## Private environment (`private.env`)

[`deploy init`](deployment.md#new-installation) writes `private.env.example`; copy it to
`private.env` with private OS permissions. See the
[private environment file](configuration.md#private-environment-file) for the format.

- [ ] `PHALANX_OWNER_TOKEN`: your own random owner bearer token (owner CLI, intake, settings).
- [ ] `PHALANX_RUNNER_TOKEN`: your own random runner token for the server, Captain and reconciler; never given to writers.
- [ ] `PHALANX_GITHUB_TOKEN`: a GitHub token for your account with read access to your repositories (reconciler, `onboard`, `ingest-issue`, issue scouting).
- [ ] `PHALANX_DB`: absolute path of your new SQLite database, created once with `phalanx-server initialize`. For PostgreSQL instead set `PHALANX_STORAGE=postgres` and a private `PHALANX_POSTGRES_DSN`, leaving `PHALANX_DB` unset ([storage modes](configuration.md#local-storage-modes)).
- [ ] `PHALANX_HOME`, `PHALANX_API_URL` and `PHALANX_SHIFT_CONFIG`: your muster directory, API base URL and shift config path (prefilled by `deploy init`; check them).

Generate tokens once for `private.env` (for example, with
`python -c "import secrets; print(secrets.token_urlsafe(32))"` for each bearer token).
Do not run standalone setup for this managed home. Rotate tokens only by replacing the
values, restarting the server and updating clients.

## Captain, charter and reconciler configuration

- [ ] `deployment.json`: absolute `server.go_binary` for your verified [Go package](../server/README.md#build-a-package), and host/port ([new installation](deployment.md#new-installation)).
- [ ] `shift.json`: `runtime`, `session_workspace` (your runtime's workspace for the worktrees folder; not needed for `codex`), `worktrees`, `work_command`/`shift_command` and per-repository `checks_environment` ([shift config](direct-path.md#run-a-captain-on-the-direct-path)).
- [ ] `charter.toml`: replace `goal = "SET_GOAL"` and review `notes`, `allowed_actions`, `escalate`, `stop_when` and `[shift]`. List `repositories` only for scoped operations such as scouting or delegated intake, not ordinary pickup. The generated defaults are editable owner policy, not Phalanx requirements: the default PR target (`checked_in`, merged on your behalf), the independent final exact-head review and merge gates, and the two-round optimization budget. Keep, tighten or relax them to match your own policy. Add `intake_delegations` only for named sessions you trust ([delegated intake](direct-path.md#captain-and-delegated-intake)).
- [ ] `reconciler.json`: a stable `reconciler_id` of your choosing, `base_url`, optional `validation_policy` and `notify_command` ([reconciler config](configuration.md#reconciler-config)).
- [ ] Validation policy: your required ready checks and optional local checks, at an absolute path outside every checkout ([validation policy](validation-policy.md)).
- [ ] Dispatch limits: Building and Total writer concurrency in Scribe ([settings and dispatch gates](../SPEC.md#settings-and-dispatch-gates)).

## Repositories and checkouts

- [ ] Register each repository with the server under your own repository ID and remote URL (`python -m phalanx register` or [`onboard`](install.md#onboard-a-repository-in-one-step)).
- [ ] Map each registered ID to your local checkout and base branch in both `shift.json` and `reconciler.json`.
- [ ] Grant repository trust in your agent runtime yourself ([repository trust](install.md#grant-repository-trust-once)).
- [ ] Configure Git/GitHub credentials for native writers on your machine; writers never use the runner token.

## GitHub issue scouting (optional)

Scouting starts disabled. To enable it, set the
[issue-scout settings](direct-path.md#periodic-github-issue-scouting) through the owner API:

- [ ] `author_login` and `author_id`: the exact login and numeric ID of the GitHub account
  that `PHALANX_GITHUB_TOKEN` authenticates as. Only that author's issues are queued
  automatically; others wait for your decision in **Needs you**.
- [ ] `cadence_minutes`. Omit `repositories` to scout every registered github.com repository
  ([scope](direct-path.md#scope-registry-default-and-explicit-overrides)); list repository IDs
  only to limit scouting deliberately.

## Google sign-in for Scribe (optional)

Set all five or none ([Google sign-in](google-sign-in.md)):

- [ ] `PHALANX_GOOGLE_CLIENT_ID` and `PHALANX_GOOGLE_CLIENT_SECRET`: from your own Google Cloud OAuth web client.
- [ ] `PHALANX_GOOGLE_REDIRECT_URL`: your Scribe origin plus `/operator/auth/google/callback`.
- [ ] `PHALANX_GOOGLE_ALLOWED_EMAILS`: your allowlisted Google accounts, each pinned as `email=subject` after its first sign-in ([pinning](google-sign-in.md)).
- [ ] `PHALANX_SESSION_SECRET`: a new random secret of at least 32 URL-safe characters.

## Client adoption

Use the Captain's [pickup checkpoint](../phalanx/prompts/captain.md#pickup-between-long-steps)
before taking and after releasing the launch hold. Hold `phx shift launch`, back up and
replace the `phx` wrapper and snapshot-bound shift commands together, then run
`phx shift client-check --config <config>`. This verifies kickoffs, not the running reconciler.

Record the UTC cutover time. Stop the exact old supervisor and reconciler process tree,
confirm it exited, and start the updated supervisor with the same config and state directory.
Changing a task action only affects future launches; an orphan can retain the state lock
even when Task Scheduler shows `Ready`. Never remove the lock file to force a takeover.

### Windows reconciler restart

Configure the scheduled action to run the adopted client's
`phx deploy run --config <deployment.json> reconciler --log <private-pass-log>`.
Pass the log as an argument so the client can check the state lock before opening it.
Use a private path with an existing parent directory. The launcher ties the worker and
its descendants to a Windows job. Stopping the task or the launcher releases the state
lock and pass log. The separate API server commits or rolls back each write in a
transaction. A client stopped during a request may lose the response, and the next
pass reconciles the recorded effects.

After updating the action, run this command from the adopted client.

```powershell
phx reconcile --restart --state "<state-dir>" --windows-task "<task name>"
```

The command stops the task, checks that the recorded old process exited and the state
lock became available, starts the updated action, and waits up to two minutes for a
clean pass from the expected client fingerprint. If a legacy orphan still holds the lock,
the command reports the last recorded PID and client revision. Verify the old process
tree and stop it before retrying. Startup failures are written to stderr and, with
`--log`, to `reconciler-startup-errors.log` in the state directory even when the pass log
cannot be opened.

### Reconciler status

From the adopted snapshot, run
`phx reconcile --status --state <state-dir> --since <cutover-time-with-timezone>`.
On Windows, add `--windows-task "<task name>"` to check the scheduler's last result.
Status exits nonzero for a stale or missing heartbeat, a different client, no clean pass
from the replacement, a failed pass, or a failed task launch. An ignored overlapping trigger
is not a failed launch. One-shot runs cannot satisfy the live-service check. For routine Captain
checks, omit `--since`. On failure, restore backups and verify the restored service before
releasing the launch hold.

For other supervisors, append stdout and stderr to private logs and preserve the
reconciler's exit code.

Server fences protect replay of completed observations and check results; an interrupted
check publishes no partial result. The OS releases the lock when its owner exits, but if
only the reconciler was forcibly terminated, confirm its check descendants have exited
before restarting so they cannot still be using the scratch worktree.

### Relay changed writer policy

Running writers keep their original kickoff and worktree docs. After adopting a client whose
writer policy changed, each Captain relays the changed section verbatim to its running writers,
including a section the worker prompt only links to, such as
[Target branch advances](writer-operations.md#target-branch-advances). To get that section's
post-merge failure flag, set `post_merge_check` in the reconciler configuration.

## Hosted Cloud Run deployment (optional)

Only for a fork that deploys through the [deploy workflow](deployment.md#automatic-cloud-run-deployment).
Set these as repository variables in your own GitHub repository; without the first two the
workflow skips.

- [ ] `PHALANX_DEPLOY_WIF_PROVIDER` and `PHALANX_DEPLOY_SERVICE_ACCOUNT`: your Workload Identity Federation provider and deploy account.
- [ ] `PHALANX_DEPLOY_PROJECT`, `PHALANX_DEPLOY_REGION`, `PHALANX_DEPLOY_SERVICE`, `PHALANX_DEPLOY_IMAGE` and `PHALANX_DEPLOY_SQL_INSTANCE`: your Google Cloud project, region, Cloud Run service, Artifact Registry repository path and Cloud SQL instance.
- [ ] `PHALANX_DEPLOY_PROBE_SECRET` (optional): your Secret Manager probe credential.
- [ ] `PHALANX_DEPLOY_PAUSED` (optional): `true` to pause deploys.
- [ ] Google sign-in variables (optional): `PHALANX_DEPLOY_GOOGLE_CLIENT_ID`, `PHALANX_DEPLOY_GOOGLE_ALLOWED_EMAILS`, `PHALANX_DEPLOY_GOOGLE_REDIRECT_URL`, `PHALANX_DEPLOY_GOOGLE_CLIENT_SECRET_NAME` and `PHALANX_DEPLOY_SESSION_SECRET_NAME` ([pipeline settings](google-sign-in.md#deploy-pipeline-settings)).
