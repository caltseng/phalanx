CREATE TABLE merge_authorizations (
        id TEXT PRIMARY KEY NOT NULL,
        scope TEXT NOT NULL CHECK (scope IN ('pull_request', 'repository', 'runtime')),
        subject TEXT NOT NULL,
        head TEXT,
        granted_by TEXT NOT NULL,
        granted_at TEXT NOT NULL,
        withdrawn_by TEXT,
        withdrawn_at TEXT,
        CHECK ((withdrawn_by IS NULL) = (withdrawn_at IS NULL))
    );

CREATE TABLE merge_requests (
        id TEXT PRIMARY KEY NOT NULL,
        execution_id TEXT NOT NULL REFERENCES executions(id),
        pr_url TEXT NOT NULL,
        head TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('requested', 'started', 'merged', 'refused')),
        authorization_id TEXT REFERENCES merge_authorizations(id),
        captain_id TEXT REFERENCES captains(id),
        merge_commit TEXT,
        reason TEXT,
        requested_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

CREATE UNIQUE INDEX merge_authorizations_active ON merge_authorizations(scope, subject) WHERE withdrawn_at IS NULL;

CREATE INDEX merge_requests_execution ON merge_requests(execution_id, requested_at DESC);

CREATE UNIQUE INDEX merge_requests_open ON merge_requests(execution_id) WHERE status IN ('requested', 'started');

PRAGMA user_version=32;
