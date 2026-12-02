CREATE TABLE phalanx.import_receipt (
    id bigint PRIMARY KEY CHECK (id = 1),
    source_fingerprint text NOT NULL CHECK (length(source_fingerprint) = 64),
    manifest bytea NOT NULL CHECK (phalanx.json_document(manifest) IS NOT NULL)
);
REVOKE ALL ON phalanx.import_receipt FROM PUBLIC;
