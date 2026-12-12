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
