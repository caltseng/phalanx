package sqlite

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
)

// Lock takes the exclusive database-adjacent <db>.service.lock that keeps one
// server or offline initializer as the store's owner. The database may not exist yet.
func Lock(database string) (*os.File, error) {
	path, err := filepath.Abs(database)
	if err != nil {
		return nil, err
	}
	resolved, err := filepath.EvalSymlinks(path)
	if errors.Is(err, fs.ErrNotExist) {
		var directory string
		if directory, err = filepath.EvalSymlinks(filepath.Dir(path)); err == nil {
			resolved = filepath.Join(directory, filepath.Base(path))
		}
	}
	if err != nil {
		return nil, err
	}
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
