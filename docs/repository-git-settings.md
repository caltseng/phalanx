# Repository Git settings

Writers share the mapped checkout's Git configuration, so the host-side client doesn't let
repository or worktree settings choose programs or hosts. It ignores repository hooks and file
monitors, and stops with an error naming any other such setting, including URL rewrites,
includes, protocol permissions, proxies, SSH commands and credential helpers. Content filters
are refused only for commands that convert files, such as creating a worktree. Launch also
requires the effective `origin` to be the registered repository before it fetches. Partial clones
fetch missing objects only during those steps, and partially cloned submodules are refused.

This is a check before each command, not isolation from a process that edits the settings at the
same moment. It also doesn't cover tracked content: a committed `.lfsconfig` can still choose the
Git LFS server.

Phalanx never edits these settings. Review the named one, then remove it or, if you trust it,
move it to your global Git configuration, which keeps working as usual. For example, install
Git LFS with `git lfs install`, not `git lfs install --local`.
