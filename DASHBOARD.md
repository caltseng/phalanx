# Phalanx dashboard (Scribe)

The accepted dashboard goals and current UI contracts live here.
[SPEC.md#operator-view](SPEC.md#operator-view) defines the product,
[IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) tracks open work, and
[decisions](docs/decisions.md) owns decision history and superseded alternatives.

**Current source:** the local board implements Home, inline details, item/execution
deep links, Queue/History, URL filters/search, sanitized reports, intake and writer
concurrency settings. Groups UI, multi-user roles and later phases are proposals.
Source contracts here are not live or D1 acceptance: performance, accessibility and owner
visual acceptance follow [Phases](#phases), and installed/service adoption requires
separate [deployment evidence](docs/deployment.md#standing-authority-for-compatible-upgrades).

## Goal

Users should see what is moving across their workspace's repositories, what needs them
and what was delivered, from phone or laptop. The eventual hosted website must remain
fast with thousands of items, many simultaneous workers and years of history.
It must not replace GitHub review, worker conversation or become an analytics warehouse.

## Who uses it

Local operation uses configured owner/runner authority, not a hard-coded identity; hosted
boards accept owner tokens or [Google sign-in](docs/google-sign-in.md). Later, workspace
roles let viewers read, members act and owners manage, with server-enforced scope and
actor records. Phones prioritize attention/replies; laptops motion/history.

## Goals

- Within five seconds, users know whether anything needs them.
- Every open row has a recorded stage/status, age and next action or wait reason.
- Every closed execution shows its one [final output](STATE_MACHINE.md#final-output-guard).
- Target scale: 10,000 open items, 200 running and 1,000,000 closed executions;
  first screen under one second, all reads bounded/paginated.
- Hosted HTTPS and same-origin stable deep links; D2 actions reuse canonical API logic.
- Show honest freshness, never stale data as live. No D1 streaming requirement.

## UI principles

Attention precedes motion, then history. Rows remain dense (about 40 on a laptop),
calm, stable under refresh and explicit about recovery. Never reorder under the pointer,
move focus/reset scroll or reset looping animation phase. Use actual lifecycle loops,
not percentage complete; retired stages belong only to immutable history.
Link to GitHub and worker chats rather than duplicate their content.
All views/filters have URLs. Relative timestamps expose absolute local/UTC times.
Use runtime/platform-neutral language and icons plus text, never color alone.

Full keyboard navigation, visible focus, WCAG 2.2 AA contrast and reduced motion apply.
Up/down or j/k navigate rows, Enter expands, Escape collapses. Narrow layouts place full
questions, wait text and links below metadata. No third-party scripts, fonts or
analytics; preserve strict CSP. Browser storage holds only the theme choice, open
Captains' helmet colors and an opted-in remembered token.

Light/dark follow the system with an Auto/Dark/Light override. Restrained thematic
motion never moves row text or layout, stays in phase across refreshes and stops under
reduced motion.

## Workload and visual reference

Rows represent bursts, bookkeeping, multi-PR goals, revision loops, prerequisites,
duplicates and interruptions; details link outputs, dependencies and findings.

Branding is PHALANX, **Push forward**, and a distinct **Scribe** label even on compact
screens; `server/assets/phalanx-brand.svg` owns the shared shield geometry. The mark
animates only on hover or keyboard focus, never idle, and reduced motion keeps it still.

Running work uses an inline three-spears glyph whose spears alone bob in a staggered loop.
Captain references use a Roman side-profile helmet. Queued uses an outlined shield;
waiting adds two bars. Capacity stays neutral. Unmerged ready/draft
uses a teal handoff arrow, verified merges/reports a green check, work that needs the
owner amber, and failure and cancellation muted. Color tokens live in
`server/assets/operator-board.css`; browser fixtures verify icon/text contrast,
glyph geometry, handoff/success distinction and reduced motion.

## Pages

Pages are Home, Queue, History, item and execution permalinks, a static public landing
page and proposed groups ([routes](docs/api.md#operator-board-data)). Item links
re-resolve the current execution; execution permalinks stay pinned.
Missing records show an error and refresh action. Details reuse one inline renderer.
In `server/assets`, `operator-board.js` owns state, reads and events; `operator-format.js`
provides shared display helpers, `operator-rows.js` renders lists and rows, and
`operator-detail.js` renders both inline and permalink details.
The packaged shell loads these separately; the original board script URL still
serves them together for cached shells that lack the module tags.
Views and filters live in the URL. Applying filters resets pagination and preserves
search; Clear resets both. Heading counts describe loaded pages; global overview counts
ignore page/filter. Home search covers goal/title text, IDs and observed PR number/URL.

The sticky toolbar groups the brand and primary navigation, live/source context with
compact controls, and a distinct workspace-summary band for global counts and applied
filters. These groups reflow into separate rows on narrower screens without hiding
controls or changing their order. Icon buttons have accessible names and keyboard
focus. One nonmodal panel opens at a time, focuses its first control, and Escape
restores trigger focus. Unapplied search/filter edits survive panel closure. Writer
settings and the account menu reparent the host's native disclosures rather than
duplicating their write paths.

### Home

The freshness chip labels the API origin **Local** or **Cloud** (or shows the host),
with the full origin on hover; it never shows tokens or server configuration.
Nonlocal boards show a sign-in card: an owner access token, optionally remembered in
this browser's storage, or [Google sign-in](docs/google-sign-in.md) when configured.
Remember a token only on a trusted device; anyone with access to that browser profile
can read it.

Sections are Needs you, Captains, Active, Queued and waiting, Awaiting merge,
and Recently closed.
Each heading describes its page count; empty sections do not claim the whole queue empty.
The top bar retains rows when reads fail and shows Live/Partial/Stale/Disconnected with
age of oldest displayed read. Live requires every enabled initial read to succeed.

**Needs you is the only attention area.** It lists what the owner alone can settle, and each
entry says what to do:

- questions a writer asked, shown as **Answer:** and the question;
- final reports that Phalanx repeatedly could not store;
- issue approvals;
- PRs that need [permission for the host to merge them](docs/sandboxed-publication.md), shown as **Allow host merge**;
- problems a Captain escalated with [`phx shift escalate`](docs/direct-sessions.md#escalate-to-the-owner);
- **No Captain is running**, because nobody else then handles open work or known problems. Sessions left open never count.

Everything else belongs to a Captain, a writer, a retry or a CI rerun. The board gives it no
color, badge, icon or count: a row says in neutral text what is happening, and the item's
Diagnostics list any known problem. Captains still receive every flag through `/v1/flags` and
their wake output. Questions Phalanx raises itself, such as a PR closed without merging, wait
on a Captain, as does work that stopped after five failures. Work that is stopping no longer
takes an answer, so its question leaves the list and the count. The section and the top bar
count the same entries; the top bar also covers other pages. If the problem list fails to load, the section says so.
Question expansion shows prompt/options/default and the exact reply command.
If the expanded detail read fails, disagrees with the displayed list row, or falls behind
a newer version already seen in either list, the freshness chip and panel mark the stale
details and hide the reply command. Paging away from a newer row won't restore an old
reply command. The expanded panel takes shared facts from the list even when the version
hasn't changed, and retains the work brief from the detail read.
On the current item page, a newer version or a replacement execution also invalidates
cached actions while the timeline loads.
Collapsed rows continue to use list data. D2 proposes forms.

When no Captain is live, one expandable entry asks the owner to start or resume one and counts
the items and problems waiting, and lists any recorded steps to reopen a Captain. It loads paginated links only when expanded, including work
beyond the current item page. Affected work stays in Queued and waiting.
Escalated problems about work outside the page lead with the work title, repository and
linked PR, then the problem, the owner's action and the first-seen age. `/v1/flags` names that
work in `subjects`. Problems on one PR or item share a row; past 20 rows they fold.
Collapsed rows wrap rather than clip and omit hashes, IDs and raw timestamps. Expanding one
shows the recorded evidence, action, IDs and timestamp with copy buttons. Problem names live
in `operator-format.js`.

Captain liveness comes from the server, never browser inference. Live Captains precede
stale ones; ended Captains sit in a collapsed disclosure. Show heartbeat, wakes and
focus/handoff; show compactions only when the runtime reports a verified count.
Full-width desktop Captain and work rows stay on one line. Stable colored helmets
identify Captains across active and completed work and link only eligible recorded
chats. Each open Captain reserves a distinct helmet color until it ends, saved per browser
so reloads, tabs and views agree; ended Captains use a color derived from their ID. The short
ID stays visible or appears on hover and focus. Copilot app and Codex runtimes show their vendors' unmodified app icons and
Claude Code shows the Claude symbol on white (sources and terms in
`server/assets/runtime-icons/SOURCES.md`), other tooling a generic named glyph. Work rows reserve fixed icon slots before the title so the
helmet and tool icon align even when titles truncate. Captain rows alone show reported machine markers,
with a separate icon/machine legend. Missing historical machine identity is omitted,
never guessed.

Issue scouting sits in a collapsed disclosure whose heading keeps scan status, failures
with recovery and the owner-approval count visible; approvals stay in Needs you.

Active means running or writer-bound; other open work is queued/waiting.
Collapsed Active and Queued rows place the repository beside the title, including at narrow
widths. Hover or expand to read a truncated title or repository.
Awaiting merge lists completed ready handoffs whose primary PR was observed open,
with exact PR links and its own pager. The section is hidden while there are none to
show (and its read has not failed); it appears as soon as one exists. Those handoffs are not counted in Recently
closed. Recently closed lists the remaining terminal executions newest first, showing
only the checked-in row when multiple executions of an item share its delivered PR, and
labels closed-unmerged, unknown PR state and unverified merges separately from
**Merged**, which requires verified delivery. History still includes all executions
that have ended, including open PR handoffs. Cancelled rows are
muted and show **Superseded** or a single-line reason in the final column, truncated as needed.

Fixture checks verify the board at the source revision. Live Scribe uses the assets in
the serving Cloud Run revision. See the [deployment guide](docs/deployment.md#automatic-cloud-run-deployment).
Open the item details for the full recorded reason and linked replacements when available,
or use **why** to open the cancellation report. Cancelled rows do not show a wanted target or timing for an
execution that never started. Consecutive supersessions with the same reason share a
collapsed disclosure within the current page; genuine delivery shortfalls still show
the wanted target. Historical reasons that explicitly identify replacement items are
resolved when displayed without rewriting the cancellation history. Ambiguous
abbreviations and dependency references are not displayed as replacements.
Dependencies and pause are not missed launches. Dependency waits read
`Waiting for <prerequisite title> to merge` (or the required milestone), with each title
linked to its item page on desktop. On narrow screens, open the row for the full list of links.
The reason tooltip and item details keep the item IDs and
recorded reasons, and an unavailable title falls back to a short item ID.

### New work item (local board)

**New work item** opens a native modal for registered repository, Markdown goal,
line-separated acceptance criteria, target, priority, optional label, publication mode
and dependencies (item ID/optional API milestone). Target defaults to `checked_in`,
displayed **Merged**. Named controls, focus containment, Escape/Close and return focus
to `+` support phone, keyboard and screen readers.

The form reuses canonical intake validation and idempotency; authorization and origin
rules are in [the API reference](docs/api.md#operator-board-data). Lost responses keep
the exact body and key for retry; only a definitive rejection unlocks fields. Success
inserts the row without changing filters, pager or scroll.

### Row anatomy

Open columns: accessible status glyph, short server-derived title, repository,
stage/time, primary PR/report, writer state and reason/next action. Writer states include
busy, idle, unconfirmed launch, stopped/error and no writer. Narrow rows wrap title/
age, metadata, then reason. Queue and wait summaries stay on one line and truncate as needed;
the status glyph and expanded details still identify the underlying status.

Open **active** age starts at the first persisted attempt and survives waits, rework and
replacements; reruns start a new clock. Before activation, **queued** age is elapsed
execution age. Allocation alone is not proof of native launch.

Closed outcomes are Merged, ready for check-in, draft published, report stored, failed
or cancelled, with closed age and output on mobile too. The label is the server's
outcome: a PR GitHub shows merged without a verified delivery (for example into another
base) stays ready for check-in, and details note the unverified merge. Closed rows keep
PR and report links; a stored failure or cancellation report stays visible beside any PR.
Writer sessions remain in the expanded details. For verified merges, show compact
`Worked 1h 3m (Queued 9h)` timing: work runs from the item's first persisted attempt to
GitHub's merge timestamp, including rework, waits and reruns. Initial queue runs from
original item enqueue to that same first attempt. Show whole hours for work of at least
10 hours and queue time of at least one hour. Omit timings without valid endpoints; a
recorded closure is not a substitute for a missing GitHub merge timestamp. Show the
wanted target only for a shortfall. Only display text maps `checked_in` to Merged; API,
filter and storage values stay exact.

Cancelled rows show the final reason instead of repeating **Cancelled**, using **Superseded** for structured supersessions
and reason-only records in the `Superseded before launch by <item ID>, <explanation>`
format. The fallback is display-only: details retain the full reason and replacement
link, while grouping still uses structured metadata.

Operator rows expose original enqueue as `item_created_at`. Closed rows also expose
`item_active_started_at`: the earliest persisted attempt through that execution, or
null if unknown. Open age still uses the per-execution `active_started_at`.

### Item detail

Keep one row expanded in place across refreshes. Show complete goal, acceptance criteria
and supporting context (**None provided** when absent). Copying a selection within the goal
box pastes only the selected goal text. Render text safely; only accepted
HTTP(S) URLs link. Facts cover lifecycle, timing, wait/resume, writer/session, output, the post-merge check result,
observed usage with explicit unknown gaps, escalated problems, questions, prerequisites, stage path
and paginated event history.

Captain/session links open only canonical runtime session URLs or safe HTTPS, never
server-side launches; unknown, unsafe or conflicting identities stay unlinked. Keep the
latest writer association after closure; session presence is only as last reported.

Target detail extends to full lifecycle rail, revision-bound checks/review evidence,
conversation actor history, dependents, duplicates, merge commit and steering versions
as remaining UI scope.

Reports render a safe, dependency-free Markdown subset in a dialog: no raw HTML, scripts
or images, and only credential-free HTTP(S) links. **Copy** writes the original Markdown
and announces success only after the clipboard write succeeds.

### Groups

Labels group work; proposed UI shows rollups/size/span and can support future campaigns.
The existing bounded group API reports page-only rollups, never full-label aggregates.

### Metrics (D3)

Server history supplies delivery/day, median/p90 cycle time by stage, revision rounds,
failure/cancellation rates and queue time, for History/groups. Repository health,
decision review and notification deep links remain later work.

## Hosting and security

Serve Scribe from the HTTPS API origin with no separate API URL or CORS. Browser sessions
follow [Google sign-in](docs/google-sign-in.md); local-board mode follows
[configuration](docs/configuration.md) and must stay off on hosted, proxied or tunneled
services. D2 actions additionally require CSRF protection, server role/workspace checks,
destructive confirmation, actor audit and rate limits. Review/merge alone never
authorizes service activation.

## Performance and data

Server projects bounded rows. The client renders only the visible page and reuses
304 snapshots. It polls every 15 seconds during interaction, slows to once a minute
after two minutes without interaction, and pauses while hidden. Returning to the tab
refreshes immediately. Unchanged responses cause no DOM writes.
Board reads also carry the deployed asset revision. A version-aware tab reloads on
an update when safe; it leaves drafts and unremembered token sessions in place and
shows an update notice instead. Tabs opened before version detection shipped need
one manual reload after saving their work.
Home bundles simultaneous execution first-page reads and applies each as it arrives.
Each bundled read has its own three-second deadline; a timed-out section returns `503`
while later sections still load, and failures never replace other sections' snapshots.
Overview and cursor pages refresh separately; older servers use separate list requests.
Learn GitHub facts only through reconciler observations; unobserved means unknown.

## API additions

[API reference](docs/api.md#operator-board-data) owns board routes, fields, filters,
caching and validation. Writer-limit rules live in
[SPEC.md](SPEC.md#settings-and-dispatch-gates); the **Writer concurrency** panel shows
Building, Delivering and Total usage and saves one Building <= Total pair.

## Phases

| Phase | Remaining acceptance |
| --- | --- |
| **D1 Local board** | Complete groups/lifecycle detail and acceptance; seed 111 historical Phalanx PRs plus 10,000 open/1,000,000 closed synthetic executions. Home under one second, every row reason/link correct, mobile/accessibility verified, owner/designated reviewer phone/laptop screenshots accepted. |
| **D2 Actions** | After D1 and proven hosted sign-in: replies/cancel/retry/rerun/pause/capacity, canonical routes, CSRF/roles/actors. |
| **D3 Insight** | After D1: metrics, repository health, Captain decision review and notification links. |

## Design questions

Notification channel selection remains open.
Select one channel per user whose messages deep-link to the affected item.
Captain decisions stay in the [decision log](docs/decisions.md), one file each, until D3 makes reviewable API
records useful. Default-branch CI must be observed locally, never inferred or fetched with
server-held Git credentials. Later hosted actions do not broaden current local authority.
