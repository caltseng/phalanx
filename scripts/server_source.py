"""Read the release declarations from Git, without building historical commits."""

import json
import re
import subprocess


POSTGRES = "server/internal/postgres/"
SQLITE_SCHEMA = "server/internal/sqlite/schema.sql"

# 2026-12-15 rollout bridge: remove once the serving and eligible rollback
# revisions all carry migration-ledger.json. These exact admin.go blobs (from
# 36e0893 and d800f99) declare the same nine migrations and tolerate extensions.
_PRE_MANIFEST_ADMIN = {"91cee684a77dcfd7c4e5f96fa264332de497cf51",
                       "d23de12c45d8f61c079a782f26ed4e57a246717f"}
_PRE_MANIFEST_NAMES = (
    "001_schema26.sql", "002_query_helpers.sql", "003_import_receipt.sql",
    "004_json_text.sql", "005_retained_sqlite26.sql", "006_dispatch_pauses.sql",
    "007_dispatch_pause_resume.sql", "008_provider_quotas.sql", "009_captain_briefings.sql",
)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf-8", timeout=30)


def read_source(repo, commit, path):
    return git(repo, "show", f"{commit}:{path}")


def go_version(mod):
    versions = re.findall(r"(?m)^[ \t]*go[ \t]+(\d+\.\d+(?:\.\d+)?(?:[a-z]+\d+)?)[ \t]*(?://[^\n]*)?$", mod)
    if len(versions) != 1:
        raise ValueError("Expected one Go version directive in server/go.mod")
    return "go" + versions[0]


def sqlite_version(sql):
    versions = re.findall(r"(?im)^[ \t]*PRAGMA\s+user_version\s*=\s*(\d+)\s*;", sql)
    if len(versions) != 1:
        raise ValueError("Expected one SQLite user_version pragma in schema.sql")
    return int(versions[0])


def migration_ledger(repo, commit):
    manifest = "migration-ledger.json"
    tree = git(repo, "ls-tree", "-r", commit, "--", POSTGRES + manifest,
               POSTGRES + "admin.go", POSTGRES + "migrations")
    files = {}
    for line in tree.splitlines():
        meta, path = line.split("\t", 1)
        mode, _, oid = meta.split()
        if mode not in {"100644", "100755"}:
            raise ValueError(f"Expected a regular PostgreSQL source file: {path}")
        files[path.removeprefix(POSTGRES)] = oid
    blobs = {name.removeprefix("migrations/"): oid for name, oid in files.items()
             if name.startswith("migrations/")}

    if manifest in files:
        entries = json.loads(read_source(repo, commit, POSTGRES + manifest))
    elif files.get("admin.go") in _PRE_MANIFEST_ADMIN:
        entries = [{"name": name, "additive": index >= 5}
                   for index, name in enumerate(_PRE_MANIFEST_NAMES)]
    else:
        raise ValueError("No PostgreSQL migration manifest for this build; "
                         "deploy through the operator upgrade procedure")
    if not isinstance(entries, list) or not entries or any(
        not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
        or type(entry.get("additive")) is not bool for entry in entries
    ) or [entry["name"] for entry in entries] != sorted(blobs):
        raise ValueError("Cannot read a complete PostgreSQL migration ledger in file order")
    return [("migrations/" + entry["name"], blobs[entry["name"]], entry["additive"])
            for entry in entries]
