# npm launch provisioning

Before first writer registration, `shift launch` runs `npm ci --ignore-scripts`
for worktrees with a root `package-lock.json`, including development dependencies.
The Captain host needs Node.js 20+, npm on `PATH`, and registry access. npm cannot
spawn child processes. An install error stops launch; fix it and retry. Launch
replays and existing writer worktrees are not reinstalled. Without a lockfile, npm
is not invoked.

A mapping with `checks_environment` defaults to `npm_dependencies: "prepared_environment"`,
preserving the [operator-prepared npm wrapper](direct-path.md#prepared-checks-environments)
and supporting dependencies that require Git or lifecycle scripts. Set `npm_dependencies`
to `"local"` when the mapped checks command uses worktree-local npm dependencies.
Writers never install dependencies themselves.

## Prepared checks refresh

On `phx shift wake`, the Captain refreshes environments mapped to the documented
[`& "<absolute path to checks.ps1>"` shim](direct-path.md#prepared-checks-environments)
for registered repositories with a ready checkout and an existing `lock.sha256`.
Give each repository a separate environment outside its checkout and writer worktrees.
Other checks prefixes and worktree-local installs are unchanged.

The wake fetches the configured base branch from the registered origin and compares its
root `package-lock.json` (UTF-8 without BOM, LF-normalized) to `lock.sha256`. No lockfile
means no npm refresh. For a new hash it stages `npm ci --ignore-scripts` from the exact base
manifest and lockfile, then installs browsers if Playwright is present. It publishes only
after provisioning succeeds, never replacing files under a running managed check. A
failed refresh leaves one non-gating flag for the Captain, retries on the next wake, and
clears the flag on recovery. Writers continue and rely on repository CI when their
worktree's lockfile cannot use the prepared environment.
