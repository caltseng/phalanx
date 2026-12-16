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
There is no removal command, and an empty `reclamation_blockers` list is not proof that
removing a worktree is safe.
