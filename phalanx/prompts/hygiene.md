# Direct worktree and resource maintenance

On scheduled wakes, run `phx shift maintenance` when `maintenance.due` is true. On handoff
the successor can catch up on its first wake after registration and capacity fill; skip
catch-up if it would block rotation or delivery and use a later scheduled wake. Use this same
command and cadence, not a second automation. It claims at most one batch per 24 hours per
local worktree root and does not replay missed intervals. If busy, skip rather than wait.

**Worktrees.** Use the default dry run unless the operator has independently verified and
enforced exclusive access to each exact target for the entire batch. Then pass `--apply`,
`--exclusive-item ITEM HEAD` for each verified target (at most five), and
`--exclusive-evidence "<sanitized evidence>"`. Freshly verify native sessions cannot restore
or use the paths, external clients cannot access them, and the checkout filesystem is safe.
An archive receipt, idle session, or Phalanx lock alone cannot prove this. Never take resources
offline or change permissions to manufacture exclusivity. See the [operator guide](../../docs/worktree-inventory.md).

**Sample.** The batch reads bounded current CPU and working-set counters plus available
memory where supported. Inspect the receipt. Unknown or unavailable counters mean skip
resource cleanup and report. Do not install tools, elevate access or read other users'
private data. High CPU is never authority to stop anything or change writer capacity.

**Preview cleanup.** Close a browser preview only when native runtime evidence binds it to a
session you created that is confirmed ended, and the preview has no live consumer. Use only the
runtime's exact-preview close action. Never kill by process name, wildcard, tree or PID, and never
stop a session to make cleanup eligible. Unknown ownership, activity or binding means skip and report.

**Report.** The local receipt records the sample, worktree candidates, outcomes and skips.
Record any native preview action, exact target, verified result, or unavailable native close
capability in handoff evidence without raw command lines. For a preview bound to a known item also use
`phx shift action --captain <id> --item <item> --action <action> --reason "<evidence; next action>"`.
Unverified cleanup is unknown, never success.
