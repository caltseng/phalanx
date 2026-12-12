# Cloud Run deployment eligibility

CI tests every `main` push, including docs-only pushes. Each push has its own CI
concurrency group so later pushes cannot displace pending CI for an earlier release.
Deploy compares the exact successful CI attempt's `before` and `after` commits, not
the head's first parent or the serving revision. Docker build and context inputs
(including vendored dependencies, embedded Markdown and SQL, shipped assets and Git
attributes), Actions workflows and local actions, and deployment scripts are eligible.
Changes to the filter itself are eligible and follow the [usual rollout safeguards](deployment.md#automatic-cloud-run-deployment).

Standalone docs and Python client prompts (`phalanx/prompts/`) are not part of the
Cloud Run image. Without changes to any eligible inputs, Deploy skips before claiming
a deployment slot or accessing Google Cloud. A docs-only push never retries an
undelivered runtime change.

## Recover a blocked release

Missing, duplicate, mismatched or incomparable push evidence blocks rollout before
cloud access. Rerun **all jobs** of the original push's CI to recreate missing or
expired evidence. If the original CI definition or Git history cannot supply a valid
range, review a new push with genuine deployment inputs or use [authorized operator recovery](deployment.md#standing-authority-for-compatible-upgrades).

When the evidence is intact, rerun the corresponding Deploy workflow for a transient
failure or if it was displaced in the deployment queue. Check the candidate SHA,
not the order in which jobs queued.
