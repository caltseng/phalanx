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
directories are refused there. `phx shift client-check` runs `work_command` in a shell with that `PATH`, so
keep the client's Python environment outside mapped checkouts too. The helper that inspects Claude Code
terminal windows is the one exception: it runs isolated from Phalanx and starts Windows PowerShell by name.

## Reconciler worktrees

The [reconciler config](configuration.md#reconciler-config) has an optional `worktrees` key: the absolute path
of the folder that holds writers' worktrees. The reconciler never runs a host tool from that folder, and uses
the key for nothing else. When the reconciler shares a host with writers, set it to the shift config's
`worktrees` value and restart the reconciler.

Without it, mapped checkouts, linked Git worktrees and the shared temp directory are still refused. A program
elsewhere in that folder, such as beside the worktrees, could run if its directory is on `PATH`.

## Missing tools

If a tool is reported missing but runs in your shell, install it outside those directories.
