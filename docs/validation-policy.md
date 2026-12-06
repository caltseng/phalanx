# Trusted reconciler validation policy

The reconciler observes required GitHub checks and runs trusted local checks serially.
Local failures raise flags, not a Phalanx gate (D3); GitHub checks, reviews and rulesets
gate merging. Writers use their [checks environment](direct-path.md#prepared-checks-environments).

Set `validation_policy` in [reconciler configuration](configuration.md#reconciler-config)
to an absolute operator-owned UTF-8 JSON file outside every worker-writable checkout.
Restrict writes to the trusted operator account. Never derive the path or commands from
an item, repository content or writer result. An absolute path alone does not establish trust.

## Schema

```json
{
  "version": 1,
  "repositories": {
    "registered-repo-id": {
      "local_checks": [
        {"name": "unit-tests", "argv": ["C:\\tools\\python.exe", "-m", "unittest"], "timeout_seconds": 600}
      ],
      "draft_checks": [],
      "ready_checks": [
        {"name": "ci", "kind": "check_run", "app_id": 42},
        {"name": "deployment-smoke", "kind": "check_run", "require_execution": true}
      ]
    }
  }
}
```

All three lists are mandatory. `null` means unavailable; `[]` explicitly declares no
requirements. `draft_checks` describes observations while a ready-mode PR is still draft;
it never authorizes promotion. Draft-only publication does not wait for policy or ready CI.
Missing ready policy waits visibly but cannot invalidate an actual verified merge.

Limits are enforced by `phalanx/validation_policy.py`; errors name the field. An invalid
policy is an error, never an empty policy.
`onboard` proposes ready checks from base-tip CI and leaves `local_checks: null`; it never
invents trusted commands.

## Local checks

Commands are literal argument lists with an absolute executable, run without a shell.
On Windows use a real `.exe`, not the `WindowsApps` store alias. Bypass and skip settings
are unsupported; remove checks that do not apply. Results are bound to the PR head
checked in a private scratch worktree.

## GitHub checks

Only github.com is supported. Deployment smoke tests must publish a GitHub check run or
status; preview readers and app-bound statuses are unsupported. Incomplete reads keep
earlier flags until a complete observation replaces them.
