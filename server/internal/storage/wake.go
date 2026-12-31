package storage

type MaintenanceWake struct {
	RequestedEpoch, StartedEpoch int64
	PendingEpochs                []int64
	Generation                   *string
	DeadlineMS                   *int64
	Confirmed                    bool
	Creator, Drain               *string
	CreatorUntilMS, DrainUntilMS *int64
}
