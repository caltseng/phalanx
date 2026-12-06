package sqlite

import (
	"os"
	"path/filepath"
)

// Lock takes the exclusive database-adjacent <db>.service.lock that keeps one
// server as an existing store's owner. A missing database fails without a lock file.
func Lock(database string) (*os.File, error) {
	path, err := filepath.Abs(database)
	if err != nil {
		return nil, err
	}
	resolved, err := filepath.EvalSymlinks(path)
	if err != nil {
		return nil, err
	}
	return lockAt(resolved)
}

// LockNew takes the same lock for a database that does not exist yet, so an
// offline initializer owns the path before creating it.
func LockNew(database string) (*os.File, error) {
	path, err := filepath.Abs(database)
	if err != nil {
		return nil, err
	}
	directory, err := filepath.EvalSymlinks(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	return lockAt(filepath.Join(directory, filepath.Base(path)))
}

func lockAt(resolved string) (*os.File, error) {
	handle, err := os.OpenFile(resolved+".service.lock", os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err := lockFile(handle); err != nil {
		handle.Close()
		return nil, err
	}
	return handle, nil
}
