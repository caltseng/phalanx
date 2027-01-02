# Host tools

Host-side commands look up `gh`, `git`, the Codex CLI, the Claude Code client and its terminal launcher,
Node.js, npm and system tools such as PowerShell on `PATH`, then, on Windows, in the saved `PATH` that
newly opened programs get, so a tool installed since the process started is found. They never use the
current directory, relative `PATH` entries, or directories that writers can change: the config's
`worktrees` and mapped checkouts, any linked Git worktree, and the shared temp directory. The tools they
start get a `PATH` without those entries. Name a configured client by its bare name or an absolute path
outside those directories.

[Prepared checks](npm-provisioning.md#prepared-checks-refresh) use the same lookup for the Captain's Node.js
and npm. A repository that needs its own version names that directory in `node-runtime.txt`, and the same
directories are refused there. `phx shift client-check` runs `work_command` in a shell with that `PATH`.

A reconciler config has no worktrees folder unless you set its optional
[`worktrees` key](configuration.md#reconciler-config).

If a tool is reported missing but runs in your shell, install it outside those directories.
