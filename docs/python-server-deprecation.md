# HTTP runtime decision

The packaged Go server is the only supported HTTP runtime. Python CLI,
Captain/writer clients, reconciler, client request models, offline server admin
and Scribe assets remain supported. Select the verified executable through
`server.go_binary` or `--go-binary`; there is no automatic fallback or
configuration rewrite.

The retired Python server-domain modules and state machine are removed, not a
test oracle or an offline workflow API. `phalanx/transitions.py` retains only
client enums, `Revision` and `item_branch`. Test setup goes through the Go HTTP
API or plain SQL for bulk and historical-state fixtures. Native Go regressions
cover the server-owned workflows.

Use the [server guide](../server/README.md) for operation and the
[release procedure](go-server-release.md) for packaging, operator-owned cutover
and rollback to a verified previous Go package on compatible current data.
Source integration does not prove live adoption.

Migration proposals, parity findings, deprecation details and the old Python
pilot are [archived history](archive/README.md), not current operating instructions.
