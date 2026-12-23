# Direct worktree and resource maintenance

On scheduled wakes with `maintenance.due`, run `phx shift maintenance` through a
supported nonblocking command and read its receipt later. If unsupported, defer to an
operator and record why. Successors catch up after registration and capacity fill.
One batch per root per 24 hours; skip if busy; no replay or separate schedule.

The batch only previews; it never removes, and its receipt never authorizes removal. Don't
remove checkouts on your own from a preview; removal needs an operator's
[exact-target operation](../../docs/worktree-inventory.md#remove-exact-targets). Reconcile any
uncertain removal per the [operator guide](../../docs/worktree-inventory.md); never force-remove.

Review current resource counters in the receipt. Unknown counters mean skip resource
cleanup. Never install tools, elevate access, read others' private data, or use high CPU
to justify stopping processes or changing capacity.

Close only an exact browser preview natively verified as bound to an ended session
you created, with no live consumer. Use the runtime's exact-preview close action only.
Never stop sessions to qualify previews. If evidence or capability is missing, skip.

Record target, verified result or skip reason in handoff evidence without raw command
lines. For known items also use `phx shift action --captain <id> --item <item> --action <action> --reason "<evidence; next action>"`.
