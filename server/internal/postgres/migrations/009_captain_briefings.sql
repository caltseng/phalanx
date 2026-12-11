-- Durable, per-Captain briefing snapshots. Only an explicit acknowledgement advances
-- the committed cursor; a pending payload remains available after interrupted delivery.
SET LOCAL search_path = phalanx, pg_catalog;

CREATE TABLE captain_briefings (
    captain_id bytea PRIMARY KEY REFERENCES captains(id),
    acknowledged_revision bigint NOT NULL DEFAULT 0 CHECK (acknowledged_revision >= 0),
    issued_revision bigint NOT NULL DEFAULT 0 CHECK (issued_revision >= acknowledged_revision),
    acknowledged_authority bytea,
    acknowledged_digest bytea,
    acknowledged_snapshot_json text COLLATE "C",
    pending_revision bigint,
    pending_authority bytea,
    pending_digest bytea,
    pending_snapshot_json text COLLATE "C",
    pending_payload_json text COLLATE "C",
    pending_full boolean NOT NULL DEFAULT false,
    updated_at bytea NOT NULL,
    CHECK ((acknowledged_revision = 0 AND acknowledged_authority IS NULL AND acknowledged_digest IS NULL
            AND acknowledged_snapshot_json IS NULL)
        OR (acknowledged_revision > 0 AND acknowledged_authority IS NOT NULL AND acknowledged_digest IS NOT NULL
            AND acknowledged_snapshot_json IS NOT NULL)),
    CHECK ((pending_revision IS NULL AND pending_authority IS NULL AND pending_digest IS NULL
            AND pending_snapshot_json IS NULL AND pending_payload_json IS NULL AND pending_full = false)
        OR (pending_revision IS NOT NULL AND pending_revision > acknowledged_revision
            AND pending_revision <= issued_revision AND pending_authority IS NOT NULL AND pending_digest IS NOT NULL
            AND pending_snapshot_json IS NOT NULL AND pending_payload_json IS NOT NULL))
);
