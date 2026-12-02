SET LOCAL search_path = phalanx, pg_catalog;

-- Keep exact JSON spelling for receipts/digests, but use native JSON navigation.
CREATE FUNCTION json_document(text) RETURNS json
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN $1::json;

CREATE FUNCTION json_compact(json) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN CASE WHEN json_typeof($1) IN ('object', 'array')
    THEN phalanx.json_compact($1::text) ELSE $1 #>> '{}' END;

-- Temporarily detach generated expressions while changing their input types.
-- SET EXPRESSION preserves column order, constraints and dependent indexes.
DROP INDEX one_open_execution;
DROP TRIGGER operator_progress_update ON executions;
ALTER TABLE work_items ALTER COLUMN label SET EXPRESSION AS (NULL::bytea);
ALTER TABLE executions ALTER COLUMN stage SET EXPRESSION AS (bytes('development'));
ALTER TABLE executions ALTER COLUMN status SET EXPRESSION AS (bytes('queued'));

DO $$
DECLARE entry record;
BEGIN
    FOR entry IN SELECT conname FROM pg_constraint
        WHERE conrelid = 'phalanx.executions'::regclass AND contype = 'c'
        AND pg_get_constraintdef(oid) ~ 'json_(bytes|raw)'
    LOOP
        EXECUTE format('ALTER TABLE phalanx.executions DROP CONSTRAINT %I', entry.conname);
    END LOOP;
    FOR entry IN SELECT table_name, column_name, column_default
        FROM information_schema.columns
        WHERE table_schema = 'phalanx' AND data_type = 'bytea'
        AND (right(column_name, 5) = '_json' OR (table_name = 'import_receipt' AND column_name = 'manifest'))
    LOOP
        IF entry.column_default IS NOT NULL THEN
            EXECUTE format('ALTER TABLE phalanx.%I ALTER COLUMN %I DROP DEFAULT', entry.table_name, entry.column_name);
        END IF;
        EXECUTE format('ALTER TABLE phalanx.%I ALTER COLUMN %I TYPE text COLLATE "C" USING convert_from(%I, ''UTF8'')',
            entry.table_name, entry.column_name, entry.column_name);
        IF entry.column_default IS NOT NULL THEN
            EXECUTE format('ALTER TABLE phalanx.%I ALTER COLUMN %I SET DEFAULT convert_from(%s, ''UTF8'')',
                entry.table_name, entry.column_name, entry.column_default);
        END IF;
    END LOOP;
END $$;

ALTER TABLE work_items ALTER COLUMN label SET EXPRESSION AS (bytes(request_json::json ->> 'label'));
ALTER TABLE executions ALTER COLUMN stage SET EXPRESSION AS (bytes(state_json::json ->> 'stage'));
ALTER TABLE executions ALTER COLUMN status SET EXPRESSION AS (bytes(state_json::json ->> 'status'));
CREATE UNIQUE INDEX one_open_execution ON executions(item_id)
    WHERE status NOT IN (bytes('completed'), bytes('failed'), bytes('cancelled'));
CREATE TRIGGER operator_progress_update AFTER UPDATE OF state_json ON executions
    FOR EACH ROW EXECUTE FUNCTION update_operator_progress();
ALTER TABLE executions ADD CHECK (json_typeof(state_json::json -> 'final_output') IS NOT NULL);
ALTER TABLE executions ADD CHECK (
    (status IN (bytes('completed'), bytes('failed'), bytes('cancelled')))
    = (json_typeof(state_json::json -> 'final_output') = 'object'));

CREATE OR REPLACE FUNCTION execution_outcome() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
DECLARE status text := NEW.state_json::json ->> 'status';
BEGIN
    NEW.outcome := phalanx.bytes(CASE
        WHEN status IN ('failed', 'cancelled') THEN status
        WHEN status <> 'completed' THEN NULL
        WHEN json_typeof(NEW.state_json::json #> '{final_output,reference}') IS NOT NULL THEN 'report_stored'
        WHEN json_typeof(NEW.state_json::json #> '{final_output,merge_commit}') = 'string' THEN 'checked_in'
        WHEN phalanx.json_flag(NEW.state_json::json #> '{final_output,draft}') THEN 'draft_published'
        ELSE 'ready_for_check_in' END);
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION update_operator_progress() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
DECLARE new_wait text := phalanx.json_compact(NEW.state_json::json -> 'wait');
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO phalanx.operator_progress(execution_id, last_advanced_at, wait_since)
        VALUES (NEW.id, NEW.created_at, CASE WHEN new_wait IS NOT NULL THEN NEW.updated_at END);
    ELSE
        UPDATE phalanx.operator_progress SET
            last_advanced_at = CASE WHEN NEW.stage IS DISTINCT FROM OLD.stage THEN NEW.updated_at ELSE last_advanced_at END,
            wait_since = CASE WHEN new_wait IS NULL THEN NULL
                WHEN new_wait IS DISTINCT FROM phalanx.json_compact(OLD.state_json::json -> 'wait') THEN NEW.updated_at ELSE wait_since END,
            revision_round = revision_round + CASE WHEN NEW.stage IS DISTINCT FROM OLD.stage
                AND NEW.stage IN (phalanx.bytes('development'), phalanx.bytes('report_drafting')) THEN 1 ELSE 0 END
        WHERE execution_id = NEW.id;
    END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION update_operator_pr() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
BEGIN
    INSERT INTO phalanx.operator_pr(execution_id, url, number, state, draft, merged,
        head_sha, additions, deletions, ci, ci_head_sha, duplicate_count)
    SELECT execution_id,
        phalanx.bytes(observation_json::json #>> '{pr,url}'),
        phalanx.bytes(observation_json::json #>> '{pr,number}'),
        phalanx.bytes(observation_json::json #>> '{pr,state}'),
        phalanx.bytes(observation_json::json #>> '{pr,draft}'),
        phalanx.bytes(observation_json::json #>> '{pr,merged}'),
        phalanx.bytes(observation_json::json #>> '{pr,head_sha}'),
        phalanx.bytes(observation_json::json #>> '{pr,additions}'),
        phalanx.bytes(observation_json::json #>> '{pr,deletions}'),
        phalanx.bytes(phalanx.json_compact(observation_json::json -> 'checks')),
        phalanx.bytes(observation_json::json #>> '{pr,head_sha}'),
        phalanx.bytes(observation_json::json ->> 'duplicate_count')
    FROM phalanx.github_observations WHERE execution_id = NEW.execution_id
    ORDER BY last_observed_at DESC, observed_at DESC, pr_url, head_sha, digest LIMIT 1
    ON CONFLICT (execution_id) DO UPDATE SET
        url = EXCLUDED.url, number = EXCLUDED.number, state = EXCLUDED.state,
        draft = EXCLUDED.draft, merged = EXCLUDED.merged, head_sha = EXCLUDED.head_sha,
        additions = EXCLUDED.additions, deletions = EXCLUDED.deletions, ci = EXCLUDED.ci,
        ci_head_sha = EXCLUDED.ci_head_sha, duplicate_count = EXCLUDED.duplicate_count;
    RETURN NULL;
END $$;

DROP FUNCTION json_bytes(bytea, text[]);
DROP FUNCTION json_raw(bytea, text[]);
DROP FUNCTION json_token_end(text, integer);
DROP FUNCTION json_string_bytes(json);
DROP FUNCTION ascii_lower(bytea);
REVOKE ALL ON FUNCTION json_document(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION json_compact(json) FROM PUBLIC;
