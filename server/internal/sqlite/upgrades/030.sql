CREATE TABLE captain_briefings (
        captain_id TEXT PRIMARY KEY NOT NULL REFERENCES captains(id),
        acknowledged_revision INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged_revision >= 0),
        issued_revision INTEGER NOT NULL DEFAULT 0 CHECK (issued_revision >= acknowledged_revision),
        acknowledged_authority TEXT,
        acknowledged_digest TEXT,
        acknowledged_snapshot_json TEXT CHECK (acknowledged_snapshot_json IS NULL OR json_valid(acknowledged_snapshot_json)),
        pending_revision INTEGER,
        pending_authority TEXT,
        pending_digest TEXT,
        pending_snapshot_json TEXT CHECK (pending_snapshot_json IS NULL OR json_valid(pending_snapshot_json)),
        pending_payload_json TEXT CHECK (pending_payload_json IS NULL OR json_valid(pending_payload_json)),
        pending_full INTEGER NOT NULL DEFAULT 0 CHECK (pending_full IN (0, 1)),
        updated_at TEXT NOT NULL,
        CHECK ((acknowledged_revision = 0 AND acknowledged_authority IS NULL AND acknowledged_digest IS NULL
                AND acknowledged_snapshot_json IS NULL)
            OR (acknowledged_revision > 0 AND acknowledged_authority IS NOT NULL AND acknowledged_digest IS NOT NULL
                AND acknowledged_snapshot_json IS NOT NULL)),
        CHECK ((pending_revision IS NULL AND pending_authority IS NULL AND pending_digest IS NULL
                AND pending_snapshot_json IS NULL AND pending_payload_json IS NULL AND pending_full = 0)
            OR (pending_revision IS NOT NULL AND pending_revision > acknowledged_revision
                AND pending_revision <= issued_revision AND pending_authority IS NOT NULL AND pending_digest IS NOT NULL
                AND pending_snapshot_json IS NOT NULL AND pending_payload_json IS NOT NULL))
    );

PRAGMA user_version=30;
