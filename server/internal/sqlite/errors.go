package sqlite

import (
	"database/sql"
	"errors"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
	driver "modernc.org/sqlite"
	sqlite3 "modernc.org/sqlite/lib"
)

// Every exported transaction operation translates errors before application
// callbacks inspect them; transaction admission/cleanup is translated as well.
func translateError(result *error) {
	*result = storageError(*result)
}

func storageError(err error) error {
	if err == nil {
		return nil
	}
	if err == sql.ErrNoRows {
		return storage.ErrNotFound
	}
	switch failure := err.(type) {
	case *storage.UnknownCommit:
		return &storage.UnknownCommit{Cause: storageError(failure.Cause), Backend: failure.Backend}
	case *storage.FinalizationFailure:
		return &storage.FinalizationFailure{Cause: storageError(failure.Cause)}
	case interface{ Unwrap() []error }:
		causes := failure.Unwrap()
		converted := make([]error, len(causes))
		for index, cause := range causes {
			converted[index] = storageError(cause)
		}
		return errors.Join(converted...)
	}
	var admission *AdmissionError
	if errors.As(err, &admission) {
		return &storage.Failure{Message: err.Error(), Backend: "SQLite", Reason: admission.Error(), Busy: true}
	}
	var failure *driver.Error
	if errors.As(err, &failure) {
		name, _ := failureName(err)
		return &storage.Failure{Message: err.Error(), Name: name, Backend: "SQLite",
			Reason: BusyReason(err), Busy: IsBusy(err)}
	}
	return err
}

func failureName(err error) (string, bool) {
	var failure *driver.Error
	if !errors.As(err, &failure) {
		return "", false
	}
	extended := map[int]string{
		sqlite3.SQLITE_CONSTRAINT_CHECK:      "SQLITE_CONSTRAINT_CHECK",
		sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY: "SQLITE_CONSTRAINT_FOREIGNKEY",
		sqlite3.SQLITE_CONSTRAINT_NOTNULL:    "SQLITE_CONSTRAINT_NOTNULL",
		sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY: "SQLITE_CONSTRAINT_PRIMARYKEY",
		sqlite3.SQLITE_CONSTRAINT_TRIGGER:    "SQLITE_CONSTRAINT_TRIGGER",
		sqlite3.SQLITE_CONSTRAINT_UNIQUE:     "SQLITE_CONSTRAINT_UNIQUE",
		sqlite3.SQLITE_CONSTRAINT_DATATYPE:   "SQLITE_CONSTRAINT_DATATYPE",
	}
	if name, ok := extended[failure.Code()]; ok {
		return name, true
	}
	description, ok := driver.ErrorCodeString[failure.Code()]
	if !ok {
		return "", false
	}
	start, end := strings.LastIndexByte(description, '('), strings.LastIndexByte(description, ')')
	if start < 0 || end <= start {
		return "", false
	}
	return description[start+1 : end], true
}
