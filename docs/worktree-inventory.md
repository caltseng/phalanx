# Direct cleanup and maintenance

Archive eligible native sessions promptly through the [creator cleanup procedure](../phalanx/prompts/cleanup.md).
Archival and Git storage reclamation are separate. No native session archive is a license to
remove its checkout, and no reclaimed checkout is proof a session was archived.

## Daily maintenance and handoff

`phx shift wake` reports whether maintenance is due. After reconciliation, the Captain runs
`phx shift maintenance` in the background on the existing scheduled wake. At rotation, the successor can run the
same overdue batch after registration and capacity fill; handoff never waits on or creates a
second cleanup schedule. The batch takes a non-waiting OS lock and claims one pass per rolling
24 hours per resolved local worktree root. Separate Captains using that root share the receipt
and lock even after process restart. A missed day does not cause a backlog of batches.

The batch previews up to five Git registrations in one repository, in path order, before
rotating to the next repository. It skips repositories without a page to inspect. The
receipt checkpoints the next page before inspecting the current one, so a stalled or
interrupted page does not block the rest of the sweep; deferred registrations can be
revisited on the next sweep. This is a sample, not the full inventory or an accounting of
unmapped paths. It never removes anything, and its
`apply_blocker` says so; `--dry-run` is accepted and changes nothing. A preview, its `selected`
list or its receipt never authorizes removal. Removal is a separate, operator-initiated
[exact-target operation](#remove-exact-targets). It also samples
current process CPU, working set, and available memory when supported. Both Windows and POSIX
samples compare CPU time across snapshots for the same PID and process start identity. Counter
failure is reported as unavailable. Rankings don't prove ownership, disposal or idleness.
Phalanx never kills processes; only an exact native preview close, when supported with
fresh ownership and no live consumer, is eligible. Unavailable native controls mean skip
and record the reason, not a process-control fallback.
The preview shares a 90-second cooperative budget across resource sampling, inventory, API and
Git calls. Resource sampling gets at most 10 seconds, and individual registration and
detailed checks are time-limited. Timed-out checks are blocked, not counted as planned
reclamation; the receipt retains other completed checks. Repository-wide evidence that
cannot be gathered within budget leaves the page unverified. If the overall deadline interrupts
detailed checks, the next batch resumes at the
first unstarted detailed check, advancing at least one registration so a stalled page cannot
pin the cursor. In-flight filesystem I/O and owned Git command cleanup can extend the return
time. A runtime without
nonblocking command support leaves the batch for the operator rather than holding the wake.

The receipt, `.<worktree-root-name>.phalanx-maintenance.json` next to the worktree root,
contains the latest claim, counter sample, preview outcomes and skips, and any unreconciled
removal hold: `uncertain` for removals recorded by receipts from before scheduling became
preview-only, `exact_apply_uncertain` for the [exact-target receipt](#remove-exact-targets).
Use an operator-controlled directory and do not share receipt contents with other users. An
expired or interrupted preview can run again at the next due interval.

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
records, and lists remaining root entries as unmapped, except Phalanx's own `.phalanx-*`
state files there. It reports logical regular-file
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
defaults to 20 and cannot exceed 50. Previews never remove anything and never authorize removal.

### Remove exact targets

Removal happens only when an operator names each checkout for that one invocation:

```
phx shift worktree-reclaim --apply --authorization "who approved, and why" \
  --target C:\path\to\worktrees\<name> <full HEAD commit> [--target PATH HEAD ...]
```

Authorization requirements, checked before anything is claimed or removed:

- One to 10 `--target PATH HEAD` pairs and a non-empty `--authorization` note, recorded in the
  receipt. The pairs are the only authority: no preview, `selected` list or receipt is read to
  choose or approve targets. Copying a preview row still requires an operator's decision.
- Each `PATH` is a literal absolute path that is a direct child of the configured worktree root
  and is already exactly its resolved form: no wildcards (`*`, `?`, `[`, `]`), `~`, `.` or `..`
  segments, trailing separators or padding; not the root, a filesystem root, a parent, a nested
  path or a dot-named entry such as a `.<name>.reclaiming` quarantine; an existing directory that
  is not a symlink, junction, other reparse point or mount. Duplicates are refused.
- Each `HEAD` is the full commit ID. Every path must be a registered direct worktree of a mapped
  repository; otherwise the whole operation is refused before any inspection for removal.
- A registered path whose verified item or HEAD differs from the named pair is left alone and
  reported as not authorized.

The operation takes the same non-waiting lock as scheduled maintenance and refuses to start
while either receipt holds an unreconciled uncertain removal. Its receipt,
`.<worktree-root-name>.phalanx-reclaim.json`, records the authorization and the exact pairs
(`exclusive`) before any removal; a refused scope is recorded as `rejected` without a hold.
Each target is then revalidated as an exact unredirected path immediately before the candidate
checks below, and removed only through the [removal fence](#removal-fence-and-independent-verification).
Removal has no shared time budget: it is bounded by the named pairs and per-command Git
timeouts, and is never interrupted between its first deletion and its last.

Recovery: an interrupted or uncertain removal holds every later removal, but not previews or
delivery. Inspect each listed path, its `.<name>.reclaiming` quarantine and Git registration
with fresh native and Git evidence, restore or preserve the checkout by hand if needed, then run
`phx shift maintenance-reconcile --started-at TIMESTAMP --evidence "verified outcomes"` with
the held receipt's timestamp. This records verification under the same lock without deleting
anything or resetting the maintenance clock. Never force-remove or globally prune.

Candidate inspection rechecks the target's checkout identity, reservation, current execution and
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

### Removal fence and independent verification

Removal needs mandatory exclusive file opens, which only Windows share modes provide. On other
hosts removal fails closed with `Host lacks mandatory exclusive file opens`: POSIX advisory
locks cannot exclude native restores or external clients, so those checkouts stay in place.
An archive receipt, free-text attestation or local Phalanx lock is not a substitute.

Under the repository's workspace lock, after the checks above pass at the exact path, removal:

1. Moves the checkout with `git worktree move` (no force) to `.<name>.reclaiming` in the same
   root. The rename is atomic and fails while any process has a file, directory or working
   directory open inside the tree, leaving the checkout in place. It vacates the exact path, so
   a restore or client creating that path makes a new object that is never touched, and Git
   refuses to check out the branch elsewhere while the quarantine holds it.
2. Opens every file and directory of the quarantine with no sharing, which fails if any other
   handle exists and keeps later opens out until deletion.
3. Through those handles, independently of Git status: requires exactly the index's files plus
   the `.git` pointer and only their parent directories (so any ignored, untracked or missing
   file or empty directory blocks), that the index equals the HEAD tree (so changes staged
   after the earlier status check block), and that every file is
   byte-identical to its index blob or exactly that blob's CRLF checkout form. It rejects NTFS
   alternate data streams on files and directories, extended attributes, extra hard links, and
   attributes other than hidden, archive, normal, compressed and not-content-indexed (read-only,
   system, sparse, encrypted, offline and cloud placeholders are preserved). It re-reads the
   pointer, registration backlink, HEAD and classified Git metadata, origin preservation, and the
   current completed execution and ended writer, then confirms no entry appeared.
4. Holds the worktree's Git metadata the same way and requires it unchanged since verification.
5. Deletes through the held handles (files, then directories), then the Git metadata, leaving
   branch and reservation refs intact. Each entry is first marked delete-pending, which refuses
   every new open; deletion proceeds only if no other process still holds it open (handles with
   only attribute, extended-attribute or synchronize access bypass share modes) and it still has
   no alternate stream or extended attribute.

Any failure before the first deletion closes the handles and moves the checkout back to its
exact path. If it cannot move back (for example, a restore recreated the path), the checkout
stays preserved in quarantine and is reported as uncertain. A deletion that stops part way,
such as on a directory where an entry was created after the final check, also stops as
uncertain; every entry already deleted was verified. Each uncertain outcome holds further
removals until reconciled.

Limits: timestamps, ACLs, owners and NTFS object IDs are not preserved; they are not content.
Files are verified up to 256 MiB each and 200,000 entries per checkout; larger ones are kept.

After a removal, `git worktree prune --dry-run` reports other stale registrations without modifying
them. Git has no per-worktree prune flag, and a quiet preview cannot make a later
global prune safe. Output separates planned and reclaimed counts and logical bytes
and groups remaining blockers, including candidates deferred by the limit. If a removal is
reported uncertain, reconcile it as above; do not force-remove or globally prune.
