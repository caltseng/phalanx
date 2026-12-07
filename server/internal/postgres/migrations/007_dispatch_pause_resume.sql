-- Optional automatic resume time for a dispatch pause, recorded when a reported
-- provider exhaustion names its reset time. NULL pauses until the owner resumes.
SET LOCAL search_path = phalanx, pg_catalog;

ALTER TABLE dispatch_pauses ADD COLUMN resume_at bytea;
