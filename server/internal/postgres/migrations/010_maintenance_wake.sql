SET LOCAL search_path = phalanx, pg_catalog;

CREATE TABLE maintenance_wake (
    id bigint PRIMARY KEY CHECK (id = 1),
    requested_epoch bigint NOT NULL DEFAULT 0 CHECK (requested_epoch >= 0),
    started_epoch bigint NOT NULL DEFAULT 0 CHECK (started_epoch BETWEEN 0 AND requested_epoch),
    pending_epochs bigint[] NOT NULL DEFAULT '{}',
    generation bytea,
    predecessor bytea,
    deadline_ms bigint,
    confirmed boolean NOT NULL DEFAULT false,
    creator bytea,
    creator_until_ms bigint,
    drain bytea,
    drain_until_ms bigint,
    CHECK ((generation IS NULL) = (deadline_ms IS NULL)),
    CHECK (predecessor IS NULL OR (generation IS NOT NULL AND predecessor <> generation)),
    CHECK ((creator IS NULL) = (creator_until_ms IS NULL)),
    CHECK ((drain IS NULL) = (drain_until_ms IS NULL)),
    CHECK (generation IS NOT NULL OR (NOT confirmed AND creator IS NULL AND drain IS NULL)),
    CHECK (creator IS NULL OR (NOT confirmed AND drain IS NULL))
);

INSERT INTO maintenance_wake(id) VALUES (1);
