"""Server-host-only admin commands. They open the server's database directly."""

import os
import hashlib
import json
from pathlib import Path
import re
import subprocess

from .config import database_path
from .file_lock import lock
from .store import initialize, snapshot


def initialize_database():
    selected = os.environ.get("PHALANX_DB", "")
    if not selected or not Path(selected).is_absolute():
        raise ValueError("Initialization requires an explicit absolute PHALANX_DB")
    path = Path(selected).resolve()
    if path.exists():
        raise ValueError("Initialization requires a new database; never overwrite existing data")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".service.lock").open("a+b") as owner:
        try:
            lock(owner)
        except OSError as exc:
            raise ValueError("Cannot acquire sole database ownership for initialization") from exc
        # Reserve the new destination exclusively, including against a concurrent initializer.
        with path.open("xb"):
            pass
        initialize(path)
    print("Initialized a new Phalanx database; no HTTP server started.")


def run_server_command(args) -> None:
    storage = getattr(args, "storage", None) or os.environ.get("PHALANX_STORAGE", "sqlite")
    if storage not in ("sqlite", "postgres"):
        raise ValueError("PHALANX_STORAGE must be sqlite or postgres")
    if storage == "postgres":
        if os.environ.get("PHALANX_DB"):
            raise ValueError("PHALANX_DB conflicts with PostgreSQL administration")
        run_postgres_command(args)
        return
    if (os.environ.get("PHALANX_POSTGRES_DSN") or os.environ.get("PHALANX_PG_MAX_CONNECTIONS")
            or any(getattr(args, name, None) for name in ("go_binary", "go_sha256", "pg_bin"))):
        raise ValueError("PostgreSQL settings conflict with SQLite administration")
    if args.server_command == "import-sqlite":
        raise ValueError("import-sqlite requires explicit PostgreSQL storage")
    if args.server_command == "initialize":
        initialize_database()
    elif args.server_command == "backup":
        snapshot(database_path(), args.destination)
    else:
        snapshot(args.source, database_path())


def run_postgres_command(args) -> None:
    selected = getattr(args, "go_binary", None) or os.environ.get("PHALANX_POSTGRES_ADMIN")
    expected = getattr(args, "go_sha256", None) or os.environ.get("PHALANX_POSTGRES_ADMIN_SHA256", "")
    if not selected or not Path(selected).is_absolute() or not Path(selected).is_file():
        raise ValueError("PostgreSQL administration requires an absolute selected --go-binary")
    binary = Path(selected).resolve(strict=True)
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or hashlib.sha256(binary.read_bytes()).hexdigest() != expected:
        raise ValueError("Selected PostgreSQL admin binary SHA-256 verification failed")
    env = dict(os.environ, PHALANX_STORAGE="postgres")
    identity = subprocess.run([str(binary), "--build-info"], env=env, capture_output=True,
                              text=True, timeout=10, check=False)
    if identity.returncode:
        raise ValueError("Selected executable is not a compatible PostgreSQL admin binary")
    try:
        build = json.loads(identity.stdout)
    except (ValueError, TypeError) as exc:
        raise ValueError("Selected PostgreSQL admin build identity is invalid") from exc
    if (not isinstance(build, dict)
            or build.get("format") != "phalanx-postgres-admin-v1"
            or build.get("logical_sqlite_schema") != 26
            or not isinstance(build.get("revision"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", build["revision"])):
        raise ValueError("Selected PostgreSQL admin binary needs a pinned compatible build identity")
    command = [str(binary), args.server_command]
    if args.server_command == "backup":
        command.append(str(args.destination.resolve()))
    elif args.server_command in ("restore", "import-sqlite"):
        command.append(str(args.source.resolve(strict=True)))
    pg_bin = getattr(args, "pg_bin", None)
    if pg_bin is not None:
        if not pg_bin.is_absolute() or not pg_bin.is_dir():
            raise ValueError("--pg-bin must be an absolute reviewed PostgreSQL 17 tools directory")
        env["PHALANX_PG_BIN"] = str(pg_bin)
    completed = subprocess.run(command, env=env, check=False)
    if completed.returncode:
        raise ValueError("Native PostgreSQL administration failed; see sanitized native diagnostic; no SQLite fallback")
