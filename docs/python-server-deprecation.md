# HTTP runtime decision

The packaged Go server is the only supported HTTP runtime. Python CLI,
Captain/writer clients, reconciler, shared domain models, offline server admin
and Scribe assets remain supported. Explicit Python HTTP selections fail;
there is no automatic fallback or configuration rewrite.

Use the [server guide](../server/README.md) for operation and the
[release procedure](go-server-release.md) for packaging, operator-owned cutover
and rollback to a verified previous Go package on compatible current data.
Source integration does not prove live adoption.

Migration proposals, parity findings, deprecation details and the old Python
pilot are [archived history](archive/README.md), not current operating instructions.
