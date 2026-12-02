CREATE SCHEMA phalanx;
SET LOCAL search_path = phalanx, pg_catalog;

-- Logical SQLite TEXT is UTF-8 bytea, including decoded U+0000.
CREATE FUNCTION bytes(text) RETURNS bytea
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN convert_to($1, 'UTF8');

CREATE FUNCTION json_document(bytea) RETURNS json
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN convert_from($1, 'UTF8')::json;

CREATE FUNCTION json_compact(raw text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN regexp_replace($1, $rx$("(?:[^"\\]|\\.)*")|[ \t\r\n]+$rx$, E'\\1', 'g');

-- PostgreSQL json retains escaped NUL, but ->> cannot decode it to text.
CREATE FUNCTION json_string_bytes(json) RETURNS bytea
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, phalanx AS $$
DECLARE
    raw text := $1::text;
    result bytea := ''::bytea;
    i integer := 2;
    ch text;
    cp integer;
    low integer;
BEGIN
    IF json_typeof($1) = 'null' THEN RETURN NULL; END IF;
    IF json_typeof($1) <> 'string' THEN
        RETURN convert_to(phalanx.json_compact(raw), 'UTF8');
    END IF;
    IF position(E'\\' IN raw) = 0 THEN
        RETURN convert_to(substr(raw, 2, length(raw) - 2), 'UTF8');
    END IF;
    WHILE i < length(raw) LOOP
        ch := substr(raw, i, 1);
        i := i + 1;
        IF ch <> E'\\' THEN
            result := result || convert_to(ch, 'UTF8');
            CONTINUE;
        END IF;
        ch := substr(raw, i, 1);
        i := i + 1;
        CASE ch
        WHEN '"' THEN result := result || decode('22', 'hex');
        WHEN E'\\' THEN result := result || decode('5c', 'hex');
        WHEN '/' THEN result := result || decode('2f', 'hex');
        WHEN 'b' THEN result := result || decode('08', 'hex');
        WHEN 'f' THEN result := result || decode('0c', 'hex');
        WHEN 'n' THEN result := result || decode('0a', 'hex');
        WHEN 'r' THEN result := result || decode('0d', 'hex');
        WHEN 't' THEN result := result || decode('09', 'hex');
        WHEN 'u' THEN
            cp := ('x' || substr(raw, i, 4))::bit(16)::integer;
            i := i + 4;
            IF cp BETWEEN 55296 AND 56319 THEN
                IF substr(raw, i, 2) <> E'\\u' THEN
                    RAISE EXCEPTION 'Invalid JSON surrogate pair';
                END IF;
                low := ('x' || substr(raw, i + 2, 4))::bit(16)::integer;
                IF low NOT BETWEEN 56320 AND 57343 THEN
                    RAISE EXCEPTION 'Invalid JSON surrogate pair';
                END IF;
                cp := 65536 + (cp - 55296) * 1024 + low - 56320;
                i := i + 6;
            ELSIF cp BETWEEN 56320 AND 57343 THEN
                RAISE EXCEPTION 'Invalid JSON surrogate pair';
            END IF;
            IF cp = 0 THEN
                result := result || decode('00', 'hex');
            ELSE
                result := result || convert_to(chr(cp), 'UTF8');
            END IF;
        ELSE RAISE EXCEPTION 'Invalid JSON string escape';
        END CASE;
    END LOOP;
    RETURN result;
END $$;

-- Locate tokens without PostgreSQL's JSON-path de-escaping (which rejects NUL
-- even when returning json rather than text). Input has already passed ::json.
CREATE FUNCTION json_token_end(raw text, start_at integer) RETURNS integer
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog AS $$
DECLARE
    i integer := start_at;
    depth integer := 0;
    ch text;
    quoted_token text;
BEGIN
    WHILE i <= length(raw) LOOP
        ch := substr(raw, i, 1);
        IF ch = '"' THEN
            quoted_token := substring(substr(raw, i) FROM $rx$^"(?:[^"\\]|\\.)*"$rx$);
            i := i + length(quoted_token);
            IF depth = 0 THEN RETURN i; END IF;
            CONTINUE;
        ELSE
            IF ch IN ('{', '[') THEN depth := depth + 1;
            ELSIF ch IN ('}', ']') THEN
                IF depth = 0 THEN RETURN i; END IF;
                depth := depth - 1;
                IF depth = 0 THEN RETURN i + 1; END IF;
            ELSIF depth = 0 AND ch IN (',', ' ', E'\t', E'\r', E'\n') THEN
                RETURN i;
            END IF;
        END IF;
        i := i + 1;
    END LOOP;
    RETURN i;
END $$;

CREATE FUNCTION json_raw(bytea, VARIADIC text[]) RETURNS json
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, phalanx AS $$
DECLARE
    raw text := phalanx.json_document($1)::text;
    part text;
    i integer;
    stop_at integer;
    key bytea;
    found boolean;
    ch text;
BEGIN
    FOREACH part IN ARRAY $2 LOOP
        raw := btrim(raw, E' \t\r\n');
        IF left(raw, 1) <> '{' THEN RETURN NULL; END IF;
        i := 2;
        found := false;
        WHILE i < length(raw) LOOP
            WHILE substr(raw, i, 1) IN (' ', E'\t', E'\r', E'\n', ',') LOOP i := i + 1; END LOOP;
            IF substr(raw, i, 1) = '}' THEN EXIT; END IF;
            stop_at := phalanx.json_token_end(raw, i);
            key := phalanx.json_string_bytes(substr(raw, i, stop_at - i)::json);
            i := stop_at;
            WHILE substr(raw, i, 1) IN (' ', E'\t', E'\r', E'\n', ':') LOOP i := i + 1; END LOOP;
            stop_at := phalanx.json_token_end(raw, i);
            IF key = phalanx.bytes(part) THEN
                raw := substr(raw, i, stop_at - i);
                found := true;
                EXIT;
            END IF;
            i := stop_at;
        END LOOP;
        IF NOT found THEN RETURN NULL; END IF;
    END LOOP;
    RETURN raw::json;
END $$;

CREATE FUNCTION json_bytes(bytea, VARIADIC text[]) RETURNS bytea
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, phalanx
RETURN phalanx.json_string_bytes(phalanx.json_raw($1, VARIADIC $2));

CREATE FUNCTION nonblank(bytea) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN length(btrim($1, decode('20', 'hex'))) > 0
    AND position(decode('00', 'hex') IN btrim($1, decode('20', 'hex'))) <> 1;

CREATE FUNCTION json_flag(json) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog AS $$
BEGIN
    IF json_typeof($1) = 'boolean' THEN RETURN $1::text = 'true'; END IF;
    IF json_typeof($1) <> 'number' THEN RETURN false; END IF;
    BEGIN
        RETURN ($1::text)::numeric = 1;
    EXCEPTION WHEN numeric_value_out_of_range THEN
        -- An out-of-range numeric cannot equal one; preserve the raw value.
        RETURN false;
    END;
END $$;

CREATE FUNCTION uniqueness_digest(bytea) RETURNS bytea
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE RETURN sha256($1);

-- A bucket-row write fences snapshots as well as serializing equal hashes.
-- Hash collisions share a bucket but are compared using the complete bytes.
CREATE TABLE uniqueness_buckets (
    kind text NOT NULL,
    digest bytea NOT NULL,
    touched boolean NOT NULL DEFAULT false,
    PRIMARY KEY (kind, digest)
);

CREATE TABLE repositories (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bytea PRIMARY KEY,
    remote bytea NOT NULL CHECK (nonblank(remote)),
    created_at bytea NOT NULL
);
CREATE TABLE work_items (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bytea PRIMARY KEY,
    repository_id bytea NOT NULL REFERENCES repositories(id),
    request_json bytea NOT NULL CHECK (json_document(request_json) IS NOT NULL),
    created_at bytea NOT NULL,
    label bytea GENERATED ALWAYS AS (json_bytes(request_json, 'label')) STORED
);
CREATE TABLE executions (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bytea PRIMARY KEY,
    item_id bytea NOT NULL REFERENCES work_items(id),
    previous_id bytea UNIQUE,
    version bigint NOT NULL CHECK (version >= 1),
    state_json bytea NOT NULL CHECK (json_document(state_json) IS NOT NULL),
    stage bytea GENERATED ALWAYS AS (json_bytes(state_json, 'stage')) STORED NOT NULL,
    status bytea GENERATED ALWAYS AS (json_bytes(state_json, 'status')) STORED NOT NULL
        CHECK (status IN (bytes('queued'), bytes('running'), bytes('waiting_for_input'),
            bytes('waiting_for_external'), bytes('completed'), bytes('failed'), bytes('cancelled'))),
    created_at bytea NOT NULL,
    updated_at bytea NOT NULL,
    queue_repository bytea REFERENCES repositories(id),
    queue_priority bigint NOT NULL DEFAULT 1,
    ready_since bigint,
    retry_at bigint,
    retry_count bigint NOT NULL DEFAULT 0,
    dependency_wait_json bytea CHECK (dependency_wait_json IS NULL OR json_document(dependency_wait_json) IS NOT NULL),
    outcome bytea,
    handoff_head bytea,
    UNIQUE (item_id, id),
    FOREIGN KEY (item_id, previous_id) REFERENCES executions(item_id, id),
    CHECK (json_typeof(json_raw(state_json, 'final_output')) IS NOT NULL),
    CHECK ((json_bytes(state_json, 'status') IN (bytes('completed'), bytes('failed'), bytes('cancelled')))
        = (json_typeof(json_raw(state_json, 'final_output')) = 'object'))
);
CREATE TABLE attempts (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bytea PRIMARY KEY,
    execution_id bytea NOT NULL REFERENCES executions(id),
    stage bytea NOT NULL,
    started_at bytea NOT NULL,
    ended_at bytea
);
CREATE TABLE transition_history (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    execution_id bytea NOT NULL REFERENCES executions(id),
    version bigint NOT NULL CHECK (version >= 1),
    attempt_id bytea REFERENCES attempts(id),
    event bytea NOT NULL,
    details_json bytea NOT NULL CHECK (json_document(details_json) IS NOT NULL),
    state_json bytea NOT NULL CHECK (json_document(state_json) IS NOT NULL),
    created_at bytea NOT NULL,
    PRIMARY KEY (execution_id, version)
);
CREATE TABLE report_drafts (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    execution_id bytea NOT NULL REFERENCES executions(id),
    revision bytea NOT NULL,
    markdown bytea NOT NULL CHECK (nonblank(markdown)),
    PRIMARY KEY (execution_id, revision)
);
CREATE TABLE reports (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    execution_id bytea PRIMARY KEY REFERENCES executions(id),
    markdown bytea NOT NULL CHECK (nonblank(markdown))
);
CREATE TABLE request_receipts (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    scope bytea NOT NULL,
    idempotency_key bytea NOT NULL,
    request_digest bytea NOT NULL,
    response_json bytea NOT NULL CHECK (json_document(response_json) IS NOT NULL),
    PRIMARY KEY (scope, idempotency_key)
);
CREATE TABLE dispatch_settings (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bigint PRIMARY KEY CHECK (id = 1),
    paused bigint NOT NULL CHECK (paused IN (0, 1)),
    max_writers bigint NOT NULL DEFAULT 10 CHECK (max_writers > 0),
    max_building_writers bigint NOT NULL DEFAULT 5 CHECK (max_building_writers > 0)
);
CREATE TABLE issue_scout_settings (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bigint PRIMARY KEY CHECK (id = 1),
    revision bigint NOT NULL DEFAULT 0,
    enabled bigint NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    cadence_minutes bigint NOT NULL DEFAULT 60,
    author_login bytea,
    author_id bigint,
    repositories_json bytea NOT NULL DEFAULT bytes('[]'),
    due_at bytea,
    changed_by bytea,
    updated_at bytea
);
CREATE TABLE captains (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bytea PRIMARY KEY,
    session_ref bytea NOT NULL,
    charter_revision bytea NOT NULL,
    pickup_json bytea NOT NULL DEFAULT bytes('{"repositories":{}}'),
    parent_id bytea REFERENCES captains(id),
    state bytea NOT NULL CHECK (state IN (bytes('active'), bytes('ending'), bytes('ended'))),
    wake_count bigint NOT NULL DEFAULT 0,
    reinforced_interval bigint NOT NULL DEFAULT 0 CHECK (reinforced_interval >= 0),
    focus_json bytea NOT NULL DEFAULT bytes('[]'),
    sessions_json bytea NOT NULL DEFAULT bytes('[]'),
    handoff_note bytea,
    created_at bytea NOT NULL,
    heartbeat_at bytea NOT NULL,
    ending_at bytea,
    compaction_count bigint CHECK (compaction_count >= 0)
);
CREATE TABLE issue_scout_passes (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bytea PRIMARY KEY,
    revision bigint NOT NULL,
    state bytea NOT NULL,
    repository_index bigint NOT NULL,
    page bigint NOT NULL,
    started_at bytea NOT NULL,
    completed_at bytea,
    claim_id bytea,
    captain_id bytea REFERENCES captains(id),
    lease_until bytea,
    retry_at bytea,
    failure_kind bytea,
    failure_status bigint,
    failures bigint NOT NULL DEFAULT 0,
    counts_json bytea NOT NULL DEFAULT bytes('{}')
);
CREATE TABLE issue_sources (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    repository_id bytea NOT NULL REFERENCES repositories(id),
    number bigint NOT NULL,
    url bytea NOT NULL,
    author_login bytea,
    author_id bigint,
    fingerprint bytea NOT NULL,
    issue_state bytea NOT NULL,
    state bytea NOT NULL,
    reason bytea NOT NULL,
    item_id bytea REFERENCES work_items(id),
    decision bytea,
    decided_by bytea,
    decided_at bytea,
    observed_by bytea NOT NULL REFERENCES captains(id),
    observed_at bytea NOT NULL,
    resume_trigger bytea NOT NULL,
    PRIMARY KEY (repository_id, number)
);
CREATE TABLE issue_scout_decisions (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    repository_id bytea NOT NULL,
    number bigint NOT NULL,
    fingerprint bytea NOT NULL,
    decision bytea NOT NULL,
    decided_by bytea NOT NULL,
    decided_at bytea NOT NULL,
    FOREIGN KEY (repository_id, number) REFERENCES issue_sources(repository_id, number)
);
CREATE TABLE report_finalizations (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    execution_id bytea PRIMARY KEY,
    intent_version bigint NOT NULL,
    failures bigint NOT NULL DEFAULT 0,
    due_at bigint,
    FOREIGN KEY (execution_id, intent_version) REFERENCES transition_history(execution_id, version)
);
CREATE TABLE operator_progress (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    execution_id bytea PRIMARY KEY REFERENCES executions(id),
    last_advanced_at bytea NOT NULL,
    wait_since bytea,
    revision_round bigint NOT NULL DEFAULT 1
);
CREATE TABLE work_dependencies (
    item_id bytea NOT NULL REFERENCES work_items(id),
    upstream_id bytea NOT NULL REFERENCES work_items(id),
    milestone bytea NOT NULL CHECK (milestone IN (bytes('report'), bytes('ready_for_check_in'), bytes('checked_in'))),
    PRIMARY KEY (item_id, upstream_id),
    CHECK (item_id <> upstream_id)
);
CREATE TABLE dependency_refresh_jobs (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    upstream_id bytea PRIMARY KEY REFERENCES work_items(id),
    cursor bytea NOT NULL,
    scheduled_at bigint NOT NULL
);
CREATE TABLE dependency_audit (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bigint PRIMARY KEY CHECK (id = 1),
    cursor bytea
);
CREATE TABLE writers (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bytea PRIMARY KEY,
    execution_id bytea NOT NULL REFERENCES executions(id),
    item_id bytea NOT NULL REFERENCES work_items(id),
    captain_id bytea NOT NULL REFERENCES captains(id),
    runtime bytea NOT NULL,
    nonce bytea NOT NULL UNIQUE,
    token_digest bytea NOT NULL UNIQUE,
    replaced_id bytea REFERENCES writers(id),
    attempt_id bytea REFERENCES attempts(id),
    state bytea NOT NULL CHECK (state IN (bytes('launching'), bytes('busy'), bytes('idle'), bytes('stopped'), bytes('error'))),
    session_id bytea,
    session_url bytea,
    created_at bytea NOT NULL,
    confirmed_at bytea,
    abandoned_at bytea,
    state_reported_at bytea,
    last_progress_at bytea,
    progress_note bytea,
    ended_at bytea,
    end_reason bytea,
    building bigint NOT NULL DEFAULT 1 CHECK (building IN (0, 1)),
    building_requested_at bytea,
    capacity_revision bigint NOT NULL DEFAULT 0
);
CREATE TABLE flags (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    kind bytea NOT NULL,
    item_id bytea NOT NULL DEFAULT ''::bytea,
    execution_id bytea NOT NULL DEFAULT ''::bytea,
    captain_id bytea NOT NULL DEFAULT ''::bytea,
    reason bytea NOT NULL,
    recovery bytea NOT NULL,
    notify_owner bigint NOT NULL DEFAULT 0,
    first_seen bytea NOT NULL,
    updated_at bytea NOT NULL,
    PRIMARY KEY (kind, item_id, execution_id, captain_id)
);
CREATE TABLE writer_usage (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    writer_id bytea PRIMARY KEY REFERENCES writers(id),
    sequence bigint NOT NULL,
    observed_at bytea NOT NULL,
    snapshot_json bytea,
    failure_json bytea
);
CREATE TABLE github_observations (
    execution_id bytea NOT NULL REFERENCES executions(id),
    pr_url bytea NOT NULL,
    head_sha bytea NOT NULL,
    digest bytea NOT NULL,
    version bigint NOT NULL,
    observed_at bytea NOT NULL,
    last_observed_at bytea NOT NULL,
    observation_json bytea NOT NULL CHECK (json_document(observation_json) IS NOT NULL)
);
CREATE TABLE local_check_results (
    execution_id bytea NOT NULL REFERENCES executions(id),
    head_sha bytea NOT NULL,
    version bigint NOT NULL,
    checked_at bytea NOT NULL,
    failures_json bytea NOT NULL CHECK (json_document(failures_json) IS NOT NULL),
    PRIMARY KEY (execution_id, head_sha)
);
CREATE TABLE reconciler_heartbeats (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    runner_id bytea PRIMARY KEY,
    last_seen bytea NOT NULL
);
CREATE TABLE captain_actions (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    id bytea PRIMARY KEY,
    execution_id bytea NOT NULL REFERENCES executions(id),
    captain_id bytea NOT NULL REFERENCES captains(id),
    version bigint NOT NULL,
    action bytea NOT NULL,
    reason bytea NOT NULL,
    created_at bytea NOT NULL
);
CREATE TABLE operator_pr (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    execution_id bytea,
    url bytea,
    number bytea,
    state bytea,
    draft bytea,
    merged bytea,
    head_sha bytea,
    additions bytea,
    deletions bytea,
    ci bytea,
    ci_head_sha bytea,
    duplicate_count bytea
);
CREATE TABLE operator_change (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    token bytea NOT NULL
);
CREATE TABLE session_archives (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    session_id bytea PRIMARY KEY,
    outcome bytea NOT NULL CHECK (outcome IN (bytes('archived'), bytes('blocked'), bytes('refused'))),
    reason bytea NOT NULL,
    reported_by bytea NOT NULL,
    updated_at bytea NOT NULL
);
CREATE TABLE item_titles (
    insertion_order bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
    item_id bytea NOT NULL REFERENCES work_items(id),
    revision bigint NOT NULL CHECK (revision >= 1),
    title bytea,
    changed_by bytea NOT NULL CHECK (changed_by = bytes('owner')),
    created_at bytea NOT NULL,
    PRIMARY KEY (item_id, revision)
);

CREATE INDEX repositories_remote_digest ON repositories(uniqueness_digest(remote));
CREATE INDEX github_observations_key_digest ON github_observations
    (uniqueness_digest(execution_id || pr_url || head_sha || digest));

CREATE FUNCTION unique_repository_remote() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
DECLARE value bytea;
DECLARE excluded bytea;
BEGIN
    IF TG_OP = 'DELETE' THEN value := OLD.remote;
    ELSE value := NEW.remote; END IF;
    INSERT INTO phalanx.uniqueness_buckets(kind, digest) VALUES ('remote', phalanx.uniqueness_digest(value))
    ON CONFLICT (kind, digest) DO UPDATE SET touched = NOT phalanx.uniqueness_buckets.touched;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    IF TG_OP = 'UPDATE' THEN excluded := OLD.id; END IF;
    IF EXISTS (SELECT FROM phalanx.repositories WHERE
        phalanx.uniqueness_digest(remote) = phalanx.uniqueness_digest(value)
        AND remote = value AND (excluded IS NULL OR id <> excluded)) THEN
        RAISE EXCEPTION USING ERRCODE = '23505', MESSAGE = 'duplicate repository remote';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER repositories_remote_unique BEFORE INSERT OR UPDATE OF id, remote OR DELETE ON repositories
    FOR EACH ROW EXECUTE FUNCTION unique_repository_remote();

CREATE FUNCTION unique_observation_key() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
DECLARE key_digest bytea;
BEGIN
    IF TG_OP = 'DELETE' THEN
        key_digest := phalanx.uniqueness_digest(OLD.execution_id || OLD.pr_url || OLD.head_sha || OLD.digest);
    ELSE
        key_digest := phalanx.uniqueness_digest(NEW.execution_id || NEW.pr_url || NEW.head_sha || NEW.digest);
    END IF;
    INSERT INTO phalanx.uniqueness_buckets(kind, digest) VALUES ('observation', key_digest)
    ON CONFLICT (kind, digest) DO UPDATE SET touched = NOT phalanx.uniqueness_buckets.touched;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    IF TG_OP = 'UPDATE' AND NEW.execution_id = OLD.execution_id AND NEW.pr_url = OLD.pr_url
        AND NEW.head_sha = OLD.head_sha AND NEW.digest = OLD.digest THEN RETURN NEW; END IF;
    IF EXISTS (SELECT FROM phalanx.github_observations WHERE
        phalanx.uniqueness_digest(execution_id || pr_url || head_sha || digest) = key_digest
        AND execution_id = NEW.execution_id AND pr_url = NEW.pr_url
        AND head_sha = NEW.head_sha AND digest = NEW.digest) THEN
        RAISE EXCEPTION USING ERRCODE = '23505', MESSAGE = 'duplicate observation key';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER github_observations_key_unique BEFORE INSERT OR UPDATE OF execution_id, pr_url, head_sha, digest OR DELETE ON github_observations
    FOR EACH ROW EXECUTE FUNCTION unique_observation_key();

CREATE INDEX work_items_by_repository ON work_items(repository_id, created_at, id);
CREATE UNIQUE INDEX one_open_execution ON executions(item_id)
    WHERE status NOT IN (bytes('completed'), bytes('failed'), bytes('cancelled'));
CREATE INDEX executions_by_item ON executions(item_id, created_at, id);
CREATE INDEX attempts_by_execution ON attempts(execution_id, stage);
CREATE UNIQUE INDEX one_open_attempt ON attempts(execution_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX one_active_issue_scout ON issue_scout_passes ((1)) WHERE completed_at IS NULL;
CREATE INDEX issue_sources_needs_owner ON issue_sources(state, observed_at, repository_id, number);
CREATE INDEX report_finalizations_due ON report_finalizations(due_at, execution_id) WHERE due_at IS NOT NULL;
CREATE INDEX operator_open ON executions
    ((CASE status WHEN bytes('waiting_for_input') THEN 0 ELSE 1 END), created_at, id)
    WHERE status NOT IN (bytes('completed'), bytes('failed'), bytes('cancelled'));
CREATE INDEX operator_closed ON executions(updated_at DESC, id DESC)
    WHERE status IN (bytes('completed'), bytes('failed'), bytes('cancelled'));
CREATE INDEX dependencies_by_upstream ON work_dependencies(upstream_id, item_id);
CREATE INDEX queue_heads ON executions(queue_repository, queue_priority, ready_since, item_id, id)
    WHERE status = bytes('queued') AND ready_since IS NOT NULL AND dependency_wait_json IS NULL;
CREATE INDEX queue_stage_heads ON executions(queue_repository, queue_priority, stage, ready_since, item_id, id)
    WHERE status = bytes('queued') AND ready_since IS NOT NULL AND dependency_wait_json IS NULL;
CREATE INDEX dependency_refresh_order ON dependency_refresh_jobs(scheduled_at, upstream_id);
CREATE INDEX input_wait_inbox ON executions(updated_at, id) WHERE status = bytes('waiting_for_input');
CREATE UNIQUE INDEX one_open_writer ON writers(execution_id) WHERE ended_at IS NULL;
CREATE INDEX writers_by_item ON writers(item_id, created_at);
CREATE INDEX captain_actions_by_execution ON captain_actions(execution_id, created_at);
CREATE INDEX work_items_by_label ON work_items(label, created_at, id) WHERE label IS NOT NULL;
CREATE INDEX operator_observed ON github_observations(execution_id, last_observed_at DESC, observed_at DESC);
CREATE INDEX operator_retry ON executions(retry_at)
    WHERE status NOT IN (bytes('completed'), bytes('failed'), bytes('cancelled'));
CREATE UNIQUE INDEX operator_pr_execution ON operator_pr(execution_id);
CREATE INDEX writers_by_captain ON writers(captain_id, ended_at);
CREATE INDEX writers_by_session ON writers(session_id);
CREATE INDEX unresolved_session_archives ON session_archives(updated_at) WHERE outcome <> bytes('archived');
CREATE INDEX waiting_writer_builds ON writers(building_requested_at, id)
    WHERE ended_at IS NULL AND building = 0 AND building_requested_at IS NOT NULL;

CREATE FUNCTION execution_outcome() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
DECLARE status bytea := phalanx.json_bytes(NEW.state_json, 'status');
BEGIN
    NEW.outcome := CASE
        WHEN status IN (phalanx.bytes('failed'), phalanx.bytes('cancelled')) THEN status
        WHEN status <> phalanx.bytes('completed') THEN NULL
        WHEN json_typeof(phalanx.json_raw(NEW.state_json, 'final_output', 'reference')) IS NOT NULL THEN phalanx.bytes('report_stored')
        WHEN json_typeof(phalanx.json_raw(NEW.state_json, 'final_output', 'merge_commit')) = 'string' THEN phalanx.bytes('checked_in')
        WHEN phalanx.json_flag(phalanx.json_raw(NEW.state_json, 'final_output', 'draft')) THEN phalanx.bytes('draft_published')
        ELSE phalanx.bytes('ready_for_check_in') END;
    RETURN NEW;
END $$;
CREATE TRIGGER execution_outcome BEFORE INSERT OR UPDATE ON executions
    FOR EACH ROW EXECUTE FUNCTION execution_outcome();

CREATE FUNCTION update_operator_progress() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
DECLARE new_wait bytea := phalanx.json_bytes(NEW.state_json, 'wait');
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO phalanx.operator_progress(execution_id, last_advanced_at, wait_since)
        VALUES (NEW.id, NEW.created_at, CASE WHEN new_wait IS NOT NULL THEN NEW.updated_at END);
    ELSE
        UPDATE phalanx.operator_progress SET
            last_advanced_at = CASE WHEN NEW.stage IS DISTINCT FROM OLD.stage THEN NEW.updated_at ELSE last_advanced_at END,
            wait_since = CASE WHEN new_wait IS NULL THEN NULL
                WHEN new_wait IS DISTINCT FROM phalanx.json_bytes(OLD.state_json, 'wait') THEN NEW.updated_at ELSE wait_since END,
            revision_round = revision_round + CASE WHEN NEW.stage IS DISTINCT FROM OLD.stage
                AND NEW.stage IN (phalanx.bytes('development'), phalanx.bytes('report_drafting')) THEN 1 ELSE 0 END
        WHERE execution_id = NEW.id;
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER operator_progress_insert AFTER INSERT ON executions
    FOR EACH ROW EXECUTE FUNCTION update_operator_progress();
CREATE TRIGGER operator_progress_update AFTER UPDATE OF state_json ON executions
    FOR EACH ROW EXECUTE FUNCTION update_operator_progress();

CREATE FUNCTION update_operator_pr() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
BEGIN
    INSERT INTO phalanx.operator_pr(execution_id, url, number, state, draft, merged,
        head_sha, additions, deletions, ci, ci_head_sha, duplicate_count)
    SELECT execution_id,
        phalanx.json_bytes(observation_json, 'pr', 'url'),
        phalanx.json_bytes(observation_json, 'pr', 'number'),
        phalanx.json_bytes(observation_json, 'pr', 'state'),
        phalanx.json_bytes(observation_json, 'pr', 'draft'),
        phalanx.json_bytes(observation_json, 'pr', 'merged'),
        phalanx.json_bytes(observation_json, 'pr', 'head_sha'),
        phalanx.json_bytes(observation_json, 'pr', 'additions'),
        phalanx.json_bytes(observation_json, 'pr', 'deletions'),
        phalanx.json_bytes(observation_json, 'checks'),
        phalanx.json_bytes(observation_json, 'pr', 'head_sha'),
        phalanx.json_bytes(observation_json, 'duplicate_count')
    FROM phalanx.github_observations WHERE execution_id = NEW.execution_id
    ORDER BY last_observed_at DESC, observed_at DESC, pr_url, head_sha, digest LIMIT 1
    ON CONFLICT (execution_id) DO UPDATE SET
        url = EXCLUDED.url, number = EXCLUDED.number, state = EXCLUDED.state,
        draft = EXCLUDED.draft, merged = EXCLUDED.merged, head_sha = EXCLUDED.head_sha,
        additions = EXCLUDED.additions, deletions = EXCLUDED.deletions, ci = EXCLUDED.ci,
        ci_head_sha = EXCLUDED.ci_head_sha, duplicate_count = EXCLUDED.duplicate_count;
    RETURN NULL;
END $$;
CREATE TRIGGER operator_pr_insert AFTER INSERT ON github_observations
    FOR EACH ROW EXECUTE FUNCTION update_operator_pr();
CREATE TRIGGER operator_pr_update AFTER UPDATE OF last_observed_at ON github_observations
    FOR EACH ROW EXECUTE FUNCTION update_operator_pr();

CREATE FUNCTION invalidate_operator() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, phalanx AS $$
BEGIN
    UPDATE phalanx.operator_change SET token = convert_to(upper(replace(gen_random_uuid()::text, '-', '')), 'UTF8');
    RETURN NULL;
END $$;
DO $$
DECLARE tab text;
DECLARE op text;
BEGIN
    FOREACH tab IN ARRAY ARRAY['work_items', 'executions', 'attempts', 'dispatch_settings',
        'writers', 'github_observations', 'transition_history', 'local_check_results',
        'captain_actions', 'writer_usage'] LOOP
        FOREACH op IN ARRAY ARRAY['insert', 'update', 'delete'] LOOP
            EXECUTE format('CREATE TRIGGER %I AFTER %s ON phalanx.%I FOR EACH ROW EXECUTE FUNCTION phalanx.invalidate_operator()',
                'operator_change_' || tab || '_' || op, op, tab);
        END LOOP;
    END LOOP;
END $$;
CREATE TRIGGER operator_change_item_titles AFTER INSERT ON item_titles
    FOR EACH ROW EXECUTE FUNCTION invalidate_operator();

INSERT INTO issue_scout_settings(id) VALUES (1);
INSERT INTO dispatch_settings(id, paused, max_writers, max_building_writers) VALUES (1, 0, 10, 5);
INSERT INTO operator_change(token) VALUES (bytes(upper(replace(gen_random_uuid()::text, '-', ''))));
INSERT INTO dependency_audit(id, cursor) VALUES (1, NULL);
