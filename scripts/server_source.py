"""Read the release declarations from Git, without building historical commits."""

import re
import subprocess


POSTGRES = "server/internal/postgres/"
SQLITE_SCHEMA = "server/internal/sqlite/schema.sql"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf-8", timeout=30)


def read_source(repo, commit, path):
    return git(repo, "show", f"{commit}:{path}")


def go_version(mod):
    versions = re.findall(r"(?m)^[ \t]*go[ \t]+(\d+\.\d+(?:\.\d+)?(?:[a-z]+\d+)?)[ \t]*(?://[^\n]*)?$", mod)
    if len(versions) != 1:
        raise ValueError("Expected one Go version directive in server/go.mod")
    return "go" + versions[0]


def without_comments(code):
    return re.sub(r'"(?:\\.|[^"\\])*"|`[^`]*`|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/',
                  lambda match: " " if match[0].startswith("/") else match[0], code,
                  flags=re.DOTALL)


def schema_version(code):
    versions = re.findall(r"(?m)^\s*const\s+SchemaVersion\s*(?:int\s+)?=\s*(\d+)[ \t]*(?:$|;)",
                          without_comments(code))
    if len(versions) != 1:
        raise ValueError("Expected one integer SchemaVersion declaration")
    return int(versions[0])


def sqlite_version(sql):
    versions = re.findall(r"(?im)^[ \t]*PRAGMA\s+user_version\s*=\s*(\d+)\s*;", sql)
    if len(versions) != 1:
        raise ValueError("Expected one SQLite user_version pragma in schema.sql")
    return int(versions[0])


def migration_ledger(admin, tree):
    code = without_comments(admin)
    blobs = {}
    for line in tree.splitlines():
        meta, path = line.split("\t", 1)
        blobs[path.removeprefix(POSTGRES)] = meta.split()[2]

    flag = re.findall(r"(?m)^\s*const\s+AdditiveLedger\s*(?:bool\s+)?=\s*(true|false)[ \t]*(?:$|;)", code)
    entry = r'"(migrations/[0-9]{3}_[a-z0-9_]+\.sql)"'
    modern = re.search(r"(?m)^[ \t]*var\s+migrationFiles\s*=\s*\[\s*\]\s*struct\s*\{[^{}]*\}\s*\{"
                       r"((?:[^{}]|\{[^{}]*\})*)\}[ \t]*(?:$|;)", code)
    if modern:
        pattern = r"\{\s*" + entry + r"\s*,\s*(true|false)\s*,?\s*\}"
        body = modern[1]
        entries = [(name, additive == "true") for name, additive in re.findall(pattern, body)]
    else:
        # Builds from before the additive ledger used a slice inline in migrationSet.
        legacy = re.search(r"\brange\s+\[\s*\]\s*string\s*\{([^{}]*)\}\s*\{", code)
        pattern = entry
        body = legacy[1] if legacy else ""
        entries = [(name, False) for name in re.findall(pattern, body)]
    names = [name for name, _ in entries]
    if ((len(flag) != 1 if modern else bool(flag) or "migrationFiles" in code)
            or not entries or not re.fullmatch(rf"\s*(?:{pattern}\s*,\s*)*{pattern}\s*,?\s*", body)
            or len(names) != len(set(names)) or set(names) != set(blobs)):
        raise ValueError("Cannot read a complete PostgreSQL migration ledger from admin.go")
    return flag == ["true"], [(name, blobs[name], additive) for name, additive in entries]
