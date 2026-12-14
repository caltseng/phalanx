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
tracked-file cleanliness are unknown; the inventory does not run checkout filters.

## Retention and interruption recovery

Archiving a native session does not establish that a direct worktree was removed. In
particular, a worker launched in a folder project uses an external linked Git worktree
inside that folder. The archive receipt and repository lock do not exclude a native
resume or a launch between preparation and writer registration.

There is no live removal command. The single-worktree reclamation primitive requires a
trusted maintenance adapter that verifies the exact retired item, execution, writer,
session, HEAD, worktree path and Git common directory and holds exclusive access through
the entire operation. The adapter must exclude all historical session restores, new
launches, and other users or processes touching the checkout, and rule out mount aliases
and filesystem data outside ordinary entries (for example, NTFS alternate streams).
Age, idle status, an archive receipt and a merged PR are not substitutes.

With that guard held, the primitive checks ownership, registration, unmodified tracked
bytes, checkout filters, ignored/untracked data, Git administration files and current
origin reachability of HEAD and its local reflog commits before a non-forced Git removal.
Unclassified metadata (including writer state) blocks removal; it is neither opened nor
purged by this operation. No branch, reservation ref or remote ref is deleted.

After an interruption, check the same identity in observation-only mode: absence requires
both the path and registration to be gone, with the branch and reservation still present.
If both remain, do not automatically retry; get fresh retirement evidence. A path or
registration left on its own requires manual investigation, not `worktree prune`.
