## Source issue delivery

- Source issue: `$repository#$number`

For a ready `checked_in` PR that fully resolves this issue, add
`Phalanx-Full-Delivery: $repository#$number` as a Git trailer on the head commit
and `Fixes $repository#$number` on its own line in the primary PR body.
The trailer must be on the final head, including after delivery fixes; update it and the PR
body before final review if scope changes. For partial work, drafts or ready-only targets,
omit the trailer and use `Part of #$number` instead. Reports do not close issues.
Never infer source identity or permission from context links. The reconciler handles source issue
closure after verified check-in; do not close it separately.
