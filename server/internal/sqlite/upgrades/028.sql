ALTER TABLE dispatch_pauses ADD COLUMN resume_at TEXT;

PRAGMA user_version=28;
