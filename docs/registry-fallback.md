# Registry fallback through GitHub Actions

`python -m phalanx muster status` and `python -m phalanx onboard` report `registries`: whether this host reaches the
npm, PyPI and Go module registries over HTTPS. Reachability is informational and never
gates onboarding or delivery. When an ecosystem is listed in `registries.unreachable`,
the Captain tells the owner once that the host network needs fixing, and writers use this
fallback instead of waiting.

## How it works

A `workflow_dispatch` workflow in the target repository runs one dependency, lockfile or
formatting command on a GitHub-hosted runner, which has registry access, and uploads the
resulting change as a patch artifact. The writer downloads the patch with `gh` (GitHub
stays reachable), reviews it, applies it to the prepared branch and commits it normally.
The runner never pushes, so the writer stays the author and the target repository's
checks, reviews and merge rules still apply.

## One-time setup per repository

Add this file as `.github/workflows/phalanx-registry-fallback.yml` through an ordinary PR
that follows the repository's own rules. `workflow_dispatch` only runs once the file is on
the default branch. Adjust the setup steps if the repository pins tool versions.

```yaml
name: Phalanx registry fallback
on:
  workflow_dispatch:
    inputs:
      ref:
        description: Branch, tag or SHA to check out (already pushed)
        required: false
      command:
        description: Command run from the repository root
        required: true
permissions:
  contents: read
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          ref: ${{ inputs.ref || github.event.repository.default_branch }}
      - uses: actions/setup-node@v6
        with:
          node-version: lts/*
      - uses: actions/setup-python@v7
        with:
          python-version: "3.x"
      - uses: actions/setup-go@v6
        with:
          go-version: stable
      - name: Run command
        env:
          COMMAND: ${{ inputs.command }}
        run: bash -euo pipefail -c "$COMMAND"
      - name: Collect changes
        run: |
          git add -A
          git diff --cached --binary > "$RUNNER_TEMP/changes.patch"
          git diff --cached --stat
      - uses: actions/upload-artifact@v6
        with:
          name: changes
          path: ${{ runner.temp }}/changes.patch
          if-no-files-found: error
```

The command arrives through an environment variable, never interpolated into the script.
Only collaborators who can dispatch workflows can run it, and the token is read-only.

## Writer steps

1. Choose a command that expresses the whole change, so it can run on the base branch
   without your unpushed edits. Examples:
   - npm: `npm install --package-lock-only left-pad@1.3.0`, or `npm install --package-lock-only`
     to relock an edited manifest on a pushed ref
   - Python: `pip install pip-tools && pip-compile requirements.in`, or `uv lock`
   - Go: `go get example.com/mod@v1.2.3 && go mod tidy`
   - Formatting: `npx prettier --write .` on your pushed branch during delivery
2. Dispatch and wait:

   ```text
   gh workflow run phalanx-registry-fallback.yml -f command="<command>" [-f ref=<pushed ref>]
   gh run list --workflow phalanx-registry-fallback.yml --limit 1
   gh run watch <run-id> --exit-status
   gh run download <run-id> --name changes --dir <directory outside the worktree>
   ```

3. Apply with `git apply --3way --index <directory>/changes.patch`, review the diff, run the
   repository's checks that do not need the registry, and commit. Record in progress notes
   that the lockfile came from the fallback run, with its URL.

If the workflow is missing and cannot be added under the repository's rules, tell the
Captain which dependency change is blocked; ask with `work question` only when no other
route can produce the lockfile.

This fallback produces a lockfile, not a local `node_modules`. For a branch with new pinned
dependencies, the Captain can [provision its reviewed lockfile](npm-provisioning.md#a-reviewed-branch-lockfile)
once a trusted registry is reachable. See [Heartbeat's prebuild setup](npm-provisioning.md#heartbeat-on-windows-x64)
for native dependencies. Never run npm install or npm ci in a prepared writer worktree;
use repository CI until the managed tree matches.
