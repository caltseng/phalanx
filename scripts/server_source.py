"""Read the release declarations from Git, without building historical commits."""

import json
import re
import subprocess


POSTGRES = "server/internal/postgres/"
SQLITE = "server/internal/sqlite/"
SQLITE_SCHEMA = SQLITE + "schema.sql"

# Reviewed additive transitions, pinned to their exact source and target builds.
# Each target's Upgrade records the step and each source's store uses servesAdditive.
_SQLITE_ADDITIVE_RELEASES = {
    30: "73427f26f47cb62b63bbce001bdf1cb3e5115567",
    31: "baaca245ef4337dcb2150e46f6e2553f49ed772d",
    32: "bca80e35dfbabe23791ae86f8b4956ec23c13f25",
    33: "007aba4b4eb365c08be78b5b6826071990326616",
}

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


def sqlite_additive_extension(repo, deployed, candidate, before, after):
    if before >= after or after - before >= len(_SQLITE_ADDITIVE_RELEASES):
        return False
    releases = [_SQLITE_ADDITIVE_RELEASES.get(version) for version in range(before, after + 1)]
    if not all(releases):
        return False

    def objects(commit, *paths):
        return git(repo, "rev-parse", *(f"{commit}:{path}" for path in paths))

    # Bind the endpoints to the reviewed schema and runtime code, not just their
    # user_version. Bind every applied SQL file to the release that reviewed it.
    source = (SQLITE_SCHEMA, SQLITE + "admin.go", SQLITE + "store.go")
    target = (*source, SQLITE + "upgrades")
    if (objects(deployed, *source) != objects(releases[0], *source)
            or objects(candidate, *target) != objects(releases[-1], *target)):
        return False
    for version, release in enumerate(releases[1:], before + 1):
        path = f"{SQLITE}upgrades/{version:03d}.sql"
        if objects(candidate, path) != objects(release, path):
            return False
    return True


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
        entries = [[name, index >= 5]
                   for index, name in enumerate(_PRE_MANIFEST_NAMES)]
    else:
        raise ValueError("No PostgreSQL migration manifest for this build; "
                         "deploy through the operator upgrade procedure")
    if not isinstance(entries, list) or not entries or any(
        not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str)
        or type(entry[1]) is not bool for entry in entries
    ) or [name for name, _ in entries] != sorted(blobs) or any(
        not re.fullmatch(rf"{version:03d}_.+\.sql", name)
        for version, (name, _) in enumerate(entries, 1)
    ):
        raise ValueError("Cannot read a complete PostgreSQL migration ledger in file order")
    return [("migrations/" + name, blobs[name], additive) for name, additive in entries]
