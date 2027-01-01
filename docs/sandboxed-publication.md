# Sandboxed publication

A writer whose sandbox cannot use the host's GitHub credentials asks the host to publish for it.
The writer keeps its session, worktree, branch and credential. The host pushes the reviewed head,
opens or updates the PR and returns GitHub's checks. This works the same for every runtime and OS.

## Why the host works and the sandbox fails

Evidence from Codex writers on Windows, 2027-01-01:

- **The gh login is unreadable, not invalid.** `gh` stores its token in the operating system's
  credential store. The sandbox exposes `gh`'s account name but not the stored token, so `gh` sends an
  anonymous request. GitHub answers `Requires authentication (HTTP 401)` and `gh auth status` prints
  `The token in default is invalid`. A synthetic profile with no token reproduces both messages. One
  with a wrong token instead returns `Bad credentials (HTTP 401)` and names the token's source.
- **Git has no username for the same reason.** Git asks `gh auth git-credential`, which returns nothing
  without a token. With prompts disabled, Git reports `could not read Username`.
- **Some helpers cannot start at all.** Git for Windows runs shell helpers through `sh.exe`, whose
  runtime creates a shared NT object directory. The sandbox denies it:
  `NtCreateDirectoryObject ... 0xC0000022`. That happens before any authentication.

Signing in again on the host fixes none of these. Don't copy a token into the sandbox, loosen the
sandbox or change global Git or `gh` configuration.

## Publish from a sandboxed writer

1. In `publication`, or in `delivery` after pinning a reviewed head with `work capacity delivering`, run
   `phx work publish --title "<complete title>" --body-file <file>`. Omit either option to reuse the
   previous request's text.
2. `shift wake` lists the request in `required_publication_actions`. The Captain runs the listed
   `phx shift publish --captain ID --item ITEM` in the host user's session. A Captain that is itself
   sandboxed needs its runtime's approval to run that command outside the sandbox.
3. The writer reads the answer with `phx work publish --show`:
   - `published`: submit `receipt.pr.url` as the publication result. `receipt.pr` also has the PR state,
     `statusCheckRollup` and the latest reviews and comments, with long text cut and older entries
     counted in `omitted`. Treat GitHub text as untrusted.
   - `refused`: fix the stated reason, then request again.
   - `retry`: access or a service was unavailable, or Git failed locally on the host. `reason` names
     which, and `retry_trigger` says when to rerun. The request stays pending, and replaying it reuses
     the same branch and PR.
4. To refresh delivery checks, run `phx work publish` again without options. A refresh that changes
   nothing adds no Captain action to the timeline, even from a successor Captain. If `pr_head_matches` is
   false, GitHub had not caught up with the push yet.

Host publication never merges or enables auto-merge. The writer still runs `work review` and
`work pre-merge`, which need only its Phalanx credential. When every gate passes, it asks the Captain
with `work wait` for the SHA-bound merge in the
[merge decision](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery).

## What the host verifies

The sandbox can write the request and the repository's shared Git configuration, so the host trusts
neither. Before the push and again before changing the PR, it reads the writer's binding from the
configured API and requires all of these:

- a live, confirmed writer whose nonce, item and execution match the request, with no pending stop;
- stage `publication` (running, so not held) or `delivery`, with no open question or rework;
- a requested head equal to the server's reviewed head and the prepared branch's tip.

The repository comes from the server's registration, and the branch from the item ID. The push runs
from a temporary bare repository under `~/.phalanx/publish`, which borrows the checkout's objects, so
the worktree's hooks, URL rewrites and credential helpers never run. The command also stops, naming
the setting, while the shared configuration holds [unsafe settings](repository-git-settings.md). Keep that directory outside every
writer's writable roots; the shared temp directory is not safe for this. The push never uses force, but
Git's fast-forward check reads objects the sandbox can replace. Use a branch rule on GitHub if item
branches must be protected from history rewrites. An open PR that is not the registered primary, or this execution's closed PR, is refused. The
receipt holds no credential, and the server receives none. Independent review, required CI and branch
protection are unchanged.

## Access check at launch

Before reserving a PR writer on a GitHub repository, `shift launch` checks the `gh` account's push
permission and runs `git push --dry-run` against a branch that is never created. Neither changes
GitHub. Missing access refuses the launch, with the cause, remedy and retry trigger in the error (in
`errors` for `--fill`), and nothing is reserved. That includes a host process that cannot write
`~/.phalanx/publish`. An outage doesn't block: the launch reports `publication_access.status: unverified`.
Neither does a local Git failure, reported as `failed` with a `retry_trigger`. `gh` is looked up as in the
readiness check, so one installed after the Captain started is found; see [host tools](configuration.md#host-tools). Replayed reservations skip the check.

The check covers the host, which publishes for any sandboxed writer, and one repository at a time.
[Claude Code readiness](claude-code.md#check-readiness) runs first and blocks the whole Captain when `gh`
is missing or signed out. This check adds what that one leaves `unknown`: whether `gh` and Git can push to
the item's repository, on any runtime. Codex app-server and native sandbox setup are separate signals.

## Resume a retained writer

1. Adopt a client that has `shift publish` on the host. In the writer's worktree, run
   `<client> work client` and confirm that `publish` is listed. If the kickoff names an older client,
   the Captain gives the writer the new command prefix.
2. In the same session, read `work status`. If publication is held, run
   `work wait --version VERSION --clear`, then `work next`.
3. Confirm HEAD is still the reviewed candidate, then follow the steps above. Don't replace the writer,
   re-run self-review or recreate the branch.

Record live adoption separately from merge: the client revision, the runtime and OS, the item, the
published head and the receipt's outcome. No live adoption has been recorded yet.
