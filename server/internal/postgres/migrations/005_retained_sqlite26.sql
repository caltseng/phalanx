-- Lossless preservation of retired columns from the documented retained
-- schema26 SQLite variant. Runtime never reads or writes these columns.
CREATE TABLE phalanx.retained_execution_affinity (
    execution_id bytea PRIMARY KEY REFERENCES phalanx.executions(id),
    queue_affinity bytea NOT NULL
);
CREATE TABLE phalanx.retained_dispatch_aging (
    id bigint PRIMARY KEY REFERENCES phalanx.dispatch_settings(id),
    aging_seconds bigint NOT NULL CHECK (aging_seconds > 0)
);
REVOKE ALL ON phalanx.retained_execution_affinity FROM PUBLIC;
REVOKE ALL ON phalanx.retained_dispatch_aging FROM PUBLIC;
