# Direct cleanup and maintenance

Archive eligible native sessions promptly through the [creator cleanup procedure](../phalanx/prompts/cleanup.md).
Archival and Git storage reclamation are separate. No native session archive is a license to
remove its checkout, and no reclaimed checkout is proof a session was archived.

## Daily maintenance and handoff

`phx shift wake` reports whether maintenance is due. After reconciliation, the Captain runs
`phx shift maintenance` on the existing scheduled wake. At rotation, the successor can run the
same overdue batch after registration and capacity fill; handoff never waits on or creates a
second cleanup schedule. The batch takes a non-waiting OS lock and claims one pass per rolling
24 hours per resolved local worktree root. Separate Captains using that root share the receipt
and lock even after process restart. A missed day does not cause a backlog of batches.

The default batch previews up to five candidates and samples current process CPU, working
set, and available memory when supported. Both Windows and POSIX samples compare CPU time
across snapshots for the same PID and process start identity. Counter
failure is reported as unavailable. Rankings don't prove ownership, disposal or idleness.
Phalanx never kills processes; only an exact native preview close, when supported with
fresh ownership and no live consumer, is eligible. Unavailable native controls mean skip
and record the reason, not a process-control fallback.

The receipt, `.<worktree-root-name>.phalanx-maintenance.json` next to the worktree root,
contains the latest claim, counter sample, exact targets, outcomes and skips. Use an
operator-controlled directory and do not share receipt contents with other users. An expired
or interrupted preview can run again at the next due interval. An interrupted or uncertain
apply holds further removals, but does not stop future previews or delivery. Inspect every
listed target's path and registration with fresh native and Git evidence, then run
`phx shift maintenance-reconcile --started-at TIMESTAMP --evidence "verified outcomes"`.
This records verification under the same lock without deleting anything or resetting the clock.

Session handoff follows the durable Captain parent chain, writer bindings and archive receipts
via `phx shift cleanup-handoff`. It doesn't transfer runtime permissions. The retiring creator
uses its own cleanup-only wake for actionable work; the successor follows unresolved bindings
without impersonating the creator. If neither the creator nor a verified native controller can
act, keep the exact session blocked pending a supported native archive delegation or creator
transfer. See [runtime capabilities](runtime-capabilities.md).

## Inventory

Run `phx shift worktree-inventory` with the Captain's usual configuration and runner
authentication. It lists Git registrations directly under the configured root for mapped
charter repositories, correlates reserved worktrees with execution and writer/session
records, and lists remaining root entries as unmapped. It reports logical regular-file
bytes, not allocated disk space, skips redirects, and excludes the shared Git directory
and its worktree administration data. It requires Git with `--no-lazy-fetch` and reads
current origin heads without fetching. Ancestry can only be proved with objects already
available locally and is left unknown when Git grafts are present. Missing evidence,
unrecognized paths and unavailable repositories are not cleanup candidates. The report
contains local paths and session identifiers; keep it with the operator.

Only the latest writer for each execution is projected. Older session identities and
tracked-file cleanliness are unknown; the inventory does not run checkout filters or
enumerate ignored files through Git. Logical sizes use a separate 60-second scan budget;
a worktree with an incomplete measurement has `logical_bytes: null`. After 120 seconds
spent on per-worktree inspection, no further inspection starts. Uninspected registrations
are still listed and blocked from reclamation. Bulk Git registration reads have a separate
180-second timeout; other repository-level calls and in-flight inspections retain their
own deadlines.

## Reclaim finished worktrees

Preview at any time with `phx shift worktree-reclaim --dry-run --limit 20`. The manual limit
defaults to 20 and cannot exceed 50. To apply a due batch, pass `--apply` and repeat
`--exclusive-item ITEM HEAD` for each exact candidate, with
`--exclusive-evidence "verified exclusion mechanism"`. Manual apply uses the same lock,
cadence and receipt as scheduled maintenance. Provide evidence only during an independently
enforced exclusive window: native sessions (including historical ones) cannot restore these
paths and external clients cannot access or move them until the batch finishes. On a shared
host where this cannot be established, leave the batch read-only. Filesystem aliases, mounts
and data outside regular entries (such as NTFS alternate streams) are not eligible. The CLI
cannot fence external clients, and an archive receipt or local Phalanx lock is not that fence.

Apply refreshes Git registrations once per repository under the local workspace lock.
The command rechecks the target's checkout identity, reservation, current execution and
ended writer, local index and worktree, and commits in HEAD and the worktree's HEAD
history. Each candidate uses fresh origin heads for its published or target branch;
if origin cannot be read, the remaining candidates in that repository are left alone
for this batch. The command does not fetch, interpret squash-merged trees as ancestry,
or use stale tracking refs. Unknown metadata (including local report drafts), in-progress Git
operations, unpreserved commits, tracked changes, all untracked files (including ignored
files), and nested Git repositories block removal. A failed or cancelled execution is not
a completed execution and is left alone. Ignore rules aren't proof that data is disposable.
Status checks disable external filters; filtered content that appears modified without
its driver is retained.

Removal uses `git worktree remove` without force to remove the selected checkout and
its registration, leaving branch and reservation refs intact. A post-removal
`git worktree prune --dry-run` reports other stale registrations without modifying
them. Git has no per-worktree prune flag, and a quiet preview cannot make a later
global prune safe. Output separates planned and reclaimed counts and logical bytes
and groups remaining blockers, including candidates deferred by the limit. If Git reports
an incomplete removal, reconcile it as above; do not force-remove or globally prune.
