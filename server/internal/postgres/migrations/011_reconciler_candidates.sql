SET LOCAL search_path = phalanx, pg_catalog;

CREATE INDEX reconciler_closed_outcome ON executions(outcome, updated_at DESC, id DESC)
    WHERE status IN (bytes('completed'),bytes('failed'),bytes('cancelled'));

CREATE INDEX reconciler_stopped_primary ON executions(updated_at DESC, id DESC)
    WHERE status IN (bytes('failed'),bytes('cancelled'))
    AND bytes(json_compact(state_json::json #> '{primary_pr}')) IS NOT NULL;
