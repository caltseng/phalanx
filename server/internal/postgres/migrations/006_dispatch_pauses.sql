-- Owner-set dispatch pauses scoped to one Captain runtime and, optionally,
-- one account. An empty account pauses every account of that runtime.
SET LOCAL search_path = phalanx, pg_catalog;

CREATE TABLE dispatch_pauses (
    runtime bytea NOT NULL CHECK (nonblank(runtime)),
    account bytea NOT NULL DEFAULT bytes(''),
    reason bytea NOT NULL CHECK (nonblank(reason)),
    paused_at bytea NOT NULL,
    PRIMARY KEY (runtime, account)
);

DO $$
DECLARE op text;
BEGIN
    FOREACH op IN ARRAY ARRAY['insert', 'update', 'delete'] LOOP
        EXECUTE format('CREATE TRIGGER %I AFTER %s ON phalanx.dispatch_pauses FOR EACH ROW EXECUTE FUNCTION phalanx.invalidate_operator()',
            'operator_change_dispatch_pauses_' || op, op);
    END LOOP;
END $$;
