# Captain resource hygiene

Use the existing scheduled Captain wake, not a new timer, service or polling loop. Coalesce queued
wakes: do not repeat hygiene within five elapsed minutes of the last recorded sample. Read that
timestamp from existing Captain conversation/handoff evidence; if unknown, take one sample,
never replay missed intervals. Carry the last sample timestamp and unresolved skips into handoff.
This is native Captain work, not an automatic OS process killer or new host authority.

Take two read-only resource snapshots one second apart with a ten-second command timeout.
Record UTC time, interval, host CPU utilization, available memory and the top ten processes by
interval CPU delta with working-set bytes. Use native OS/runtime inspection available on the host;
normalize process CPU by elapsed time and logical processor count, never treat lifetime CPU
seconds as current utilization. Label unsupported/unavailable counters unknown and report the
specific error/capability gap; do not install tools, elevate access or scan other users' private data.
High CPU is diagnostic evidence, not permission to stop anything or change writer capacity.

Inspect at most three candidate browser-preview groups per pass using the fresh native session
inventory already read during reconciliation. Cleanup requires ALL of the following:
- Native runtime evidence binds the preview instance and its exclusive process group to a session
  created by this Captain. Same OS account, process name, age, command line or an old PID alone
  proves neither ownership nor inactivity. A predecessor's previews require creator cleanup or
  explicit existing owner authority, not inferred authority from handoff.
- The owning session is confirmed natively ended/stopped AND its preview is confirmed closed,
  detached with no live consumer, or orphaned by the runtime. Idle/waiting/stale sessions, old
  timestamps, low CPU and absent/partial inventory do not prove inactivity. Preserve active
  previews even when their owning session ended; unknown ownership/activity means skip and report.
- Every member is exclusively preview-owned, with verified owner identity, PID, creation/start
  identity, root/descendant relationships and runtime preview/session binding. Preserve Captain,
  coding sessions, main app, ordinary browsers and other users' processes. Shared WebView/browser
  hosts, mixed groups, unsupported platforms and incomplete membership/identity evidence must skip.
- Existing charter/host permissions allow that exact preview cleanup. This policy grants no new
  process-control, service, trust or credential permissions; missing authority means report the
  responsible owner and resume trigger while continuing other hygiene and delivery.

Prefer the runtime's exact-preview close/dispose action after rechecking current activity and
binding. For residual OS termination, revalidate every member's exact process identity and group
membership immediately before acting, and use identity-bound native handles or an equivalent
race-safe operation that refuses PID reuse. Never use process-name kills, wildcard kills, blind
parent/tree termination or a check-then-kill by numeric PID; if safe targeting is unavailable,
skip and report. Never stop a session to manufacture cleanup eligibility. Reopened previews,
new descendants, identity drift or uncertain close/termination results require fresh inspection,
not broader termination or blind retry.

After an attempted cleanup, verify the exact original identities exited and protected sessions/
active previews remain responsive. Repeat the same resource sample once with matched interval
and counters; report before/after CPU, available memory and observed working-set reduction,
distinguishing exited-group working set from actual host memory reclaimed. Do not promise a CPU
drop or attribute concurrent workload changes to cleanup. Record candidate/session identities,
eligibility evidence, skipped reasons, action, exit verification and errors in existing
conversation/handoff evidence, without raw sensitive command lines. Record the timestamp and
sample even when no candidates qualify. For a preview bound to a known work item, also use
`phx shift action --captain <id> --item <item> --action <action> --reason "<evidence; next action>"`;
never invent an item for host-wide observations. Failed verification is
unknown/failed, never successful cleanup. Surface inspection/close/termination/reporting errors
explicitly with responsible actor and next action; no repeated cleanup attempts within the wake.
