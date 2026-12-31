# Hosted CI diagnostics during development

For a PR item in `development`, use this path when local checks cannot answer a diagnostic
question. Use `work status` to confirm the development attempt is active, `writer.building=true`,
and no stop or hold applies. Keep Building and Total. Do not call `work capacity delivering`
or submit a stage result for the diagnostic commit.

Review the exact diagnostic commit separately from the prepared delivery branch. Follow the
item's restrictions and the repository's checks, review, workflow and data rules. Do not push
secrets or private data outside its authorized scope. Choose an approved CI workflow that can
run without a PR and a unique, unused temporary branch (for example, `phalanx-diagnostics/ITEM-RUN`)
on the verified `origin`. Never use the base, prepared or primary PR branch, or trigger release
or deployment workflows.

Replace `DIAGNOSTIC_SHA` with the full commit SHA and `DIAGNOSTIC_BRANCH` with the chosen branch.
The empty lease requires the destination ref to be absent. The other options suppress implicit
tag and submodule pushes, so only the diagnostic branch is published.

```text
git push --no-follow-tags --recurse-submodules=no --force-with-lease=refs/heads/DIAGNOSTIC_BRANCH: origin DIAGNOSTIC_SHA:refs/heads/DIAGNOSTIC_BRANCH
```

If pushes to the diagnostic branch do not trigger the chosen workflow and it supports
`workflow_dispatch`, run `gh workflow run CI_WORKFLOW --ref DIAGNOSTIC_BRANCH` when permitted.
Find and watch the exact run:

```text
gh run list --workflow CI_WORKFLOW --branch DIAGNOSTIC_BRANCH --commit DIAGNOSTIC_SHA
gh run watch RUN_ID --exit-status
```

Verify the workflow, branch and full head SHA before using the run's logs. If no permitted workflow
runs there, report that limitation rather than opening a diagnostic PR. Reconcile uncertain pushes
or dispatches before retrying. Record the SHA, branch, run URL and result via `work progress`.
Do not register the branch or count its checks as delivery evidence. Continue the same development
attempt on the prepared branch; the actual candidate still requires normal self-review and handoff.
