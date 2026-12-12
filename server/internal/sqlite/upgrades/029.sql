CREATE TABLE provider_quotas (
        runtime TEXT NOT NULL CHECK (length(trim(runtime)) > 0),
        account TEXT NOT NULL DEFAULT '',
        captain_id TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        reported_at TEXT NOT NULL,
        snapshot_json TEXT NOT NULL,
        applied_pause TEXT,
        PRIMARY KEY (runtime, account)
    ) WITHOUT ROWID;

CREATE TABLE quota_settings (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        pause_percent INTEGER NOT NULL
            CHECK (typeof(pause_percent) = 'integer' AND pause_percent BETWEEN 1 AND 99)
    ) WITHOUT ROWID;

CREATE TRIGGER operator_change_provider_quotas_delete AFTER DELETE ON provider_quotas
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

CREATE TRIGGER operator_change_provider_quotas_insert AFTER INSERT ON provider_quotas
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

CREATE TRIGGER operator_change_provider_quotas_update AFTER UPDATE ON provider_quotas
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

CREATE TRIGGER operator_change_quota_settings_delete AFTER DELETE ON quota_settings
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

CREATE TRIGGER operator_change_quota_settings_insert AFTER INSERT ON quota_settings
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

CREATE TRIGGER operator_change_quota_settings_update AFTER UPDATE ON quota_settings
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

PRAGMA user_version=29;
