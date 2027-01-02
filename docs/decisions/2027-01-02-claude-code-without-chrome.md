# Claude Code sessions start without Chrome

Phalanx starts Claude Code writers and Captains with `--no-chrome` unless the owner's `claude_code` setting includes `--chrome`. This declines browser access for that session, answers no prompt and changes no setting. A terminal writer that stays at another startup question is reported to the owner once; see [Startup questions](../claude-code.md#startup-questions).

Decided by: Writer (item 25f5b16f)
