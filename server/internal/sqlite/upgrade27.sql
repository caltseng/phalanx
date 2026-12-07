CREATE TABLE dispatch_pauses (
        runtime TEXT NOT NULL CHECK (length(trim(runtime)) > 0),
        account TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
        paused_at TEXT NOT NULL,
        PRIMARY KEY (runtime, account)
    ) WITHOUT ROWID;

CREATE TRIGGER operator_change_dispatch_pauses_delete AFTER DELETE ON dispatch_pauses
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

CREATE TRIGGER operator_change_dispatch_pauses_insert AFTER INSERT ON dispatch_pauses
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

CREATE TRIGGER operator_change_dispatch_pauses_update AFTER UPDATE ON dispatch_pauses
            BEGIN UPDATE operator_change SET token = hex(randomblob(16)); END;

PRAGMA user_version=27;
