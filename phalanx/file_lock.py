"""Storage-free OS file locking shared by deployment, the reconciler and workspaces."""

from contextlib import contextmanager
import os
from pathlib import Path
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def lock(handle) -> None:
    """Take a nonblocking exclusive lock; closing the handle releases it."""
    if os.name == "nt":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _open(path: Path, error):
    try:
        return path.open("a+b")
    except OSError as exc:
        raise error(f"Cannot open lock at {path}: {exc}") from exc


@contextmanager
def try_file_lock(path: Path, *, error=OSError):
    """Hold the lock at `path` without waiting; yield whether it was acquired."""
    with _open(path, error) as handle:
        try:
            lock(handle)
        except OSError:
            yield False
            return
        yield True


@contextmanager
def wait_file_lock(path: Path, *, error=OSError, timeout: float = 30):
    """Serialize an operation across local processes and threads, waiting up to `timeout` seconds."""
    with _open(path, error) as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                lock(handle)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise error(f"Cannot acquire lock at {path}: {exc}") from exc
                time.sleep(0.05)
        # Closing the file releases the lock, including on exceptions and process exit.
        yield
