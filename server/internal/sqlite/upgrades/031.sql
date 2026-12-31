CREATE INDEX reconciler_closed_outcome ON executions(outcome, updated_at DESC, id DESC)
    WHERE status IN ('completed','failed','cancelled');

CREATE INDEX reconciler_stopped_primary ON executions(updated_at DESC, id DESC)
    WHERE status IN ('failed','cancelled') AND json_extract(state_json,'$.primary_pr') IS NOT NULL;

PRAGMA user_version=31;
