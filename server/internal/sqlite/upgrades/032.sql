CREATE TABLE issue_scout_cursors (
        repository_id TEXT PRIMARY KEY NOT NULL REFERENCES repositories(id),
        since TEXT NOT NULL,
        page INTEGER NOT NULL
    );

PRAGMA user_version=32;
