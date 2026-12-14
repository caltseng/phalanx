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

The Captain rotates through one environment per maintenance pass (on wake or the
focused heartbeat after filling capacity), keeping its place across handoffs and
deferring maintenance when there are writers to launch. This applies to environments mapped to the documented
[`& "<absolute path to checks.ps1>"` shim](direct-path.md#prepared-checks-environments)
for registered repositories with a ready checkout and an existing `lock.sha256`.
Give each repository a separate environment outside its checkout and writer worktrees.
Other checks prefixes and worktree-local installs are unchanged.

The wake fetches the configured base branch from the registered origin and compares its
root `package-lock.json` (UTF-8 without BOM, LF-normalized) to the prepared stamps. No
lockfile means no npm refresh. For a new hash, it stages `npm ci --ignore-scripts` from
the exact base manifest and lockfile and publishes the stamp and dependencies in an
adjacent `<environment>.phalanx-npm` directory. Reserve that sibling path and make the
parent writable by the Captain. Keep the paired `.phalanx-npm-owner` files with their
directories. Refresh leaves unowned directories alone and retries interrupted
publication. Separating the trees keeps Node from resolving dependencies
through the legacy tree and leaves already running checks and older shims safe.

Automatic refresh reuses the already provisioned `ms-playwright` browser cache only
when every installed Playwright copy still matches its browser manifest; it never runs
newly downloaded install code as the Captain. If lifecycle hooks or a different
browser set are needed, the Captain repairs the original environment with approved tooling. For initial setup,
use an empty `lock.sha256` to enable script-free refresh, or prepare the dependencies
and Playwright browsers with approved tooling and stamp the base lockfile hash.
A failed refresh leaves one non-gating Captain flag, retries on later wakes, and clears
the flag on recovery. Writers use repository CI when no prepared stamp matches.
