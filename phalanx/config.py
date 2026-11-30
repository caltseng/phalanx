import os
from pathlib import Path


def database_path() -> Path:
    return Path(os.environ.get("PHALANX_DB", ".phalanx/phalanx.sqlite3")).resolve()
