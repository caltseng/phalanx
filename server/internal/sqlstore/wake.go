package sqlstore

import (
	"encoding/json"
	"errors"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) EarliestFinalization() (*int64, error) {
	var due *int64
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT MIN(due_at) FROM report_finalizations WHERE due_at IS NOT NULL`).Scan(&due)
	return due, err
}

func (tx *Tx) MaintenanceWake() (storage.MaintenanceWake, error) {
	var wake storage.MaintenanceWake
	if tx.conn.dialect != Postgres {
		return wake, errors.New("maintenance wake requires PostgreSQL")
	}
	var pending []byte
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT requested_epoch, started_epoch, array_to_json(pending_epochs), generation, predecessor, deadline_ms,
		confirmed, creator, creator_until_ms, drain, drain_until_ms FROM maintenance_wake WHERE id=1`).
		Scan(&wake.RequestedEpoch, &wake.StartedEpoch, &pending, &wake.Generation, &wake.Predecessor, &wake.DeadlineMS,
			&wake.Confirmed, &wake.Creator, &wake.CreatorUntilMS, &wake.Drain, &wake.DrainUntilMS)
	if err == nil {
		err = json.Unmarshal(pending, &wake.PendingEpochs)
	}
	return wake, err
}

func (tx *Tx) SaveMaintenanceWake(wake storage.MaintenanceWake) error {
	if tx.conn.dialect != Postgres {
		return errors.New("maintenance wake requires PostgreSQL")
	}
	pending, err := json.Marshal(append([]int64{}, wake.PendingEpochs...))
	if err != nil {
		return err
	}
	var id int
	return tx.conn.QueryRowContext(tx.ctx, `UPDATE maintenance_wake SET requested_epoch=?, started_epoch=?,
		pending_epochs=ARRAY(SELECT value::bigint FROM json_array_elements_text(convert_from(?, 'UTF8')::json)),
		generation=?, predecessor=?, deadline_ms=?, confirmed=(?::bigint=1), creator=?, creator_until_ms=?, drain=?, drain_until_ms=?
		WHERE id=1 RETURNING id`, wake.RequestedEpoch, wake.StartedEpoch, pending, wake.Generation, wake.Predecessor, wake.DeadlineMS,
		wake.Confirmed, wake.Creator, wake.CreatorUntilMS, wake.Drain, wake.DrainUntilMS).Scan(&id)
}
