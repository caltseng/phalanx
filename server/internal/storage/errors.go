package storage

import (
	"errors"
)

var ErrNotFound = errors.New("storage record not found")

// UnknownCommit requires original-receipt/current-state reconciliation, not
// callback replay. Backend is diagnostic text supplied by the implementation.
type UnknownCommit struct {
	Cause   error
	Backend string
}

func (e *UnknownCommit) Error() string {
	return e.Backend + " commit outcome unknown: " + e.Cause.Error()
}
func (e *UnknownCommit) Unwrap() error { return e.Cause }

// FinalizationFailure means the savepoint was successfully rolled back and
// released; the enclosing transaction may persist the existing retry decision.
type FinalizationFailure struct{ Cause error }

func (e *FinalizationFailure) Error() string { return e.Cause.Error() }
func (e *FinalizationFailure) Unwrap() error { return e.Cause }

// Failure carries backend diagnostics without exposing a driver's error type.
// Name is the stable diagnostic used in persisted finalization failure reasons.
type Failure struct {
	Message string
	Name    string
	Backend string
	Reason  string
	Busy    bool
}

func (e *Failure) Error() string { return e.Message }

func IsFailure(err error) bool {
	var failure *Failure
	return errors.As(err, &failure)
}

func IsBusy(err error) bool {
	var failure *Failure
	return errors.As(err, &failure) && failure.Busy
}

func UnavailableMessage(err error) string {
	var failure *Failure
	if errors.As(err, &failure) {
		return failure.Backend + " store unavailable (" + failure.Reason + "); retry the same request"
	}
	return "Store unavailable; retry the same request"
}

func FailureName(err error) (string, bool) {
	var failure *Failure
	if errors.As(err, &failure) && failure.Name != "" {
		return failure.Name, true
	}
	return "", false
}
