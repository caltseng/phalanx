-- Latest provider quota observation per Captain runtime and account, and the
-- optional owner threshold that proactively applies a scoped dispatch pause.
SET LOCAL search_path = phalanx, pg_catalog;

CREATE TABLE provider_quotas (
    runtime bytea NOT NULL CHECK (nonblank(runtime)),
    account bytea NOT NULL DEFAULT bytes(''),
    captain_id bytea NOT NULL,
    observed_at bytea NOT NULL,
    reported_at bytea NOT NULL,
    snapshot_json text COLLATE "C" NOT NULL,
    applied_pause bytea,
    PRIMARY KEY (runtime, account)
);

CREATE TABLE quota_settings (
    id bigint PRIMARY KEY CHECK (id = 1),
    pause_percent bigint NOT NULL CHECK (pause_percent BETWEEN 1 AND 99)
);

DO $$
DECLARE target text;
DECLARE op text;
BEGIN
    FOREACH target IN ARRAY ARRAY['provider_quotas', 'quota_settings'] LOOP
        FOREACH op IN ARRAY ARRAY['insert', 'update', 'delete'] LOOP
            EXECUTE format('CREATE TRIGGER %I AFTER %s ON phalanx.%I FOR EACH ROW EXECUTE FUNCTION phalanx.invalidate_operator()',
                'operator_change_' || target || '_' || op, op, target);
        END LOOP;
    END LOOP;
END $$;
