# Direct worktree inventory and retention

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

Preview with `phx shift worktree-reclaim --dry-run --limit 20`. Use `--apply` instead
to remove the verified batch. Dry run is the default; the limit defaults to 20 and
cannot exceed 50. Only apply during exclusive maintenance: make sure native sessions
cannot resume against these paths and that no external process is editing or moving
these checkouts. Do not apply over filesystem aliases/mounts or where data is kept
outside regular entries (such as NTFS alternate streams). An archive receipt by itself
does not guarantee exclusive access.

Apply refreshes Git registrations once per repository under the local workspace lock.
The command rechecks the target's checkout identity, reservation, current execution and
ended writer, local index and worktree, and commits in HEAD and the worktree's HEAD
history. Each candidate uses fresh origin heads for its published or target branch;
if origin cannot be read, the remaining candidates in that repository are left alone
for this batch. The command does not fetch, interpret squash-merged trees as ancestry,
or use stale tracking refs. Unknown metadata (including local report drafts), in-progress Git
operations, unpreserved commits, tracked changes, non-ignored untracked files and
nested Git repositories (including ignored bare repositories) block removal. Other
ignored output such as `node_modules`, build products and test artifacts is disposable.
Status checks disable external filters; filtered content that appears modified without
its driver is retained.

Removal uses `git worktree remove` without force to remove the selected checkout and
its registration, leaving branch and reservation refs intact. A post-removal
`git worktree prune --dry-run` reports other stale registrations without modifying
them. Git has no per-worktree prune flag, and a quiet preview cannot make a later
global prune safe. Output separates planned and reclaimed counts and logical bytes
and groups remaining blockers, including candidates deferred by the limit. If Git
reports an incomplete removal, inspect both the worktree and its registration before
retrying; do not force-remove or globally prune to clear the error.
