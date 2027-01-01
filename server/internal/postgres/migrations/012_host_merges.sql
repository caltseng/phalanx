-- Owner permission for the host to merge a sandboxed writer's PR, and those writers' merge requests.
SET LOCAL search_path = phalanx, pg_catalog;

CREATE TABLE merge_authorizations (
    id bytea PRIMARY KEY,
    scope bytea NOT NULL CHECK (scope IN (bytes('pull_request'), bytes('repository'), bytes('runtime'))),
    subject bytea NOT NULL CHECK (nonblank(subject)),
    head bytea,
    granted_by bytea NOT NULL,
    granted_at bytea NOT NULL,
    withdrawn_by bytea,
    withdrawn_at bytea,
    CHECK ((withdrawn_by IS NULL) = (withdrawn_at IS NULL))
);

CREATE TABLE merge_requests (
    id bytea PRIMARY KEY,
    execution_id bytea NOT NULL REFERENCES executions(id),
    pr_url bytea NOT NULL,
    head bytea NOT NULL,
    status bytea NOT NULL CHECK (status IN (bytes('requested'), bytes('started'), bytes('merged'), bytes('refused'))),
    authorization_id bytea REFERENCES merge_authorizations(id),
    captain_id bytea REFERENCES captains(id),
    merge_commit bytea,
    reason bytea,
    requested_at bytea NOT NULL,
    updated_at bytea NOT NULL
);

CREATE UNIQUE INDEX merge_authorizations_active ON merge_authorizations(scope, subject) WHERE withdrawn_at IS NULL;
CREATE INDEX merge_requests_execution ON merge_requests(execution_id, requested_at DESC);
CREATE UNIQUE INDEX merge_requests_open ON merge_requests(execution_id) WHERE status IN (bytes('requested'), bytes('started'));
