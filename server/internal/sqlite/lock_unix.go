//go:build linux || darwin

package sqlite

import (
	"os"

	"golang.org/x/sys/unix"
)

func lockFile(handle *os.File) error {
	return unix.Flock(int(handle.Fd()), unix.LOCK_EX|unix.LOCK_NB)
}
