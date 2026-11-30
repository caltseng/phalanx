from contextlib import closing, contextmanager
from pathlib import Path
import os
import sqlite3
from tempfile import TemporaryDirectory

from .schema import SCHEMA


APPLICATION_ID = 0x50484C58  # PHLX
SCHEMA_VERSION = 26
BUSY_TIMEOUT = 2  # seconds

@contextmanager
def connect(path: Path, *, mode: str = "rw"):
    """Open a short-lived connection with explicit SQL transaction control."""
    uri = f"{path.resolve().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT, autocommit=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = EXTRA")
        yield db


@contextmanager
def write_transaction(path: Path, *, create: bool = False):
    """Run an offline write transaction, rolling back on failure when the connection closes."""
    with connect(path, mode="rwc" if create else "rw") as db:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.execute("COMMIT")


def _check_supported(app_id: int, version: int) -> None:
    if app_id != APPLICATION_ID or version != SCHEMA_VERSION:
        raise ValueError("Unsupported Phalanx database identity or schema version; "
                         "existing stores require explicit offline conversion")


def initialize(path: Path) -> None:
    """Create the canonical schema on an empty store; never upgrade an existing one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with write_transaction(path, create=True) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        if version == 0:
            if app_id or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise ValueError("Database is not an empty SQLite database or a Phalanx store")
        else:
            _check_supported(app_id, version)
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("Phalanx requires SQLite DELETE journal mode")

        if version == 0:
            for statement in SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def snapshot(source: Path, destination: Path) -> None:
    """Copy a validated SQLite snapshot to a new path without overwriting files."""
    if destination.exists():
        raise FileExistsError(destination)
    with TemporaryDirectory(prefix=".phalanx-copy-", dir=destination.parent) as staging:
        candidate = Path(staging) / "snapshot.sqlite3"
        with connect(source, mode="ro") as live, connect(candidate, mode="rwc") as copy:
            live.backup(copy)
            app_id = copy.execute("PRAGMA application_id").fetchone()[0]
            version = copy.execute("PRAGMA user_version").fetchone()[0]
            _check_supported(app_id, version)
            if [row[0] for row in copy.execute("PRAGMA integrity_check")] != ["ok"]:
                raise ValueError("SQLite snapshot failed integrity_check")
            copy.execute("PRAGMA journal_mode = DELETE")
        os.link(candidate, destination)
