# Host tools

Host-side commands look up `gh`, `git` and the Claude Code client and its terminal launcher on `PATH`,
then, on Windows, in the saved `PATH` that newly opened programs get, so a tool installed since the
process started is found. They never use the current directory, relative `PATH` entries, or directories
that writers can change: the config's `worktrees` and mapped checkouts, any linked Git worktree, and the
shared temp directory. The tools they start get a `PATH` without those entries. Name a configured client
by its bare name or an absolute path outside those directories.

If a tool is reported missing but runs in your shell, install it outside those directories.
