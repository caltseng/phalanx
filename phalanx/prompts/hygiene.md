# Captain resource hygiene

Skip if the last recorded sample is under five minutes old; never replay missed intervals.
This grants no new process-control, service, trust or credential authority.

**Sample.** Take one bounded, read-only host sample: CPU, available memory and the top processes
by current (not lifetime) CPU and working set. Label unavailable counters unknown; do not install
tools, elevate access or read other users' private data. High CPU is evidence, never permission
to stop anything or change writer capacity.

**Preview cleanup.** Close a browser preview only when native runtime evidence binds it to a
session you created that is confirmed ended, and the preview has no live consumer. Use only the
runtime's exact-preview close action. Never kill by process name, wildcard, tree or PID, and never
stop a session to make cleanup eligible. Unknown ownership, activity or binding means skip and report.

**Report.** In existing handoff evidence, without raw command lines, record the sample time,
candidates, skip reasons, actions, verified results and errors with next action; carry
skips forward. For a preview bound to a known item also use
`phx shift action --captain <id> --item <item> --action <action> --reason "<evidence; next action>"`.
Unverified cleanup is unknown, never success.
