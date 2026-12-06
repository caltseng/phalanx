-- Singleton rows a new store starts with; Go test fixtures build DDL-only databases.
INSERT INTO issue_scout_settings (id) VALUES (1);
INSERT INTO dispatch_settings VALUES (1, 0, 10, 5);
INSERT INTO operator_change VALUES (hex(randomblob(16)));
INSERT INTO dependency_audit (id, cursor) VALUES (1, NULL);
