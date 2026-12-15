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

## Retention

Archiving a native session does not establish that a direct worktree was removed. In
particular, a worker launched in a folder project uses an external linked Git worktree
inside that folder. The archive receipt and repository lock do not exclude a native
resume or a launch between preparation and writer registration.

There is no removal command. The `reclamation_blockers` field lists problems the
inventory found for that row; an empty list is not proof that removal is safe. Age,
idle status, an archive receipt and a merged PR do not rule out a session restore,
a new launch, concurrent access or local data that the inventory does not inspect.
