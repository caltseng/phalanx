"""Own a disposable PG17 cluster and retain credential-free acceptance evidence."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


def require_postgres17(version):
    match = re.search(r"\(PostgreSQL\)\s+([0-9]+)(?:\.[0-9]+)+\b", version)
    if match is None or int(match[1]) != 17:
        raise RuntimeError("Real PostgreSQL 17 is required")


def import_recovery_evidence(events):
    output = "".join(event.get("Output", "") for event in events
                     if event.get("Test") == "TestSQLiteImportAtomicReplayAndCurrentDataBackup")
    marker = "PG07_IMPORT_RECOVERY "
    for line in output.splitlines():
        if marker in line:
            return json.loads(line.split(marker, 1)[1])
    raise RuntimeError("Required complete synthetic import/recovery manifest missing")


class EvidenceResult(unittest.TextTestResult):
    def startTest(self, test):
        self.started = time.monotonic()
        self.outcome = "passed"
        super().startTest(test)

    def stopTest(self, test):
        self.records.append({"id": test.id(), "seconds": time.monotonic() - self.started,
                             "outcome": self.outcome, "evidence": getattr(test, "evidence", {})})
        super().stopTest(test)

    def addFailure(self, test, err):
        self.outcome = "failed"
        super().addFailure(test, err)

    def addError(self, test, err):
        self.outcome = "failed"
        super().addError(test, err)

    def addSubTest(self, test, subtest, err):
        self.records.append({"id": subtest.id(), "outcome": "failed" if err else "passed"})
        if err:
            self.outcome = "failed"
        super().addSubTest(test, subtest, err)

    def addSkip(self, test, reason):
        self.addFailure(test, (AssertionError, AssertionError("Required PostgreSQL test skipped"), None))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--go-command", action="append", help="Repeat for each argument in a prepared Go prefix")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    go = args.go_command or ["go"]
    suffix = ".exe" if os.name == "nt" else ""
    tools = {name: args.pg_bin.resolve() / (name + suffix)
             for name in ("initdb", "pg_ctl", "postgres", "psql", "pg_dump", "pg_restore")}
    for tool in tools.values():
        if not tool.is_file():
            raise RuntimeError("Missing PostgreSQL prerequisite: " + tool.name)
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("PG", "PHALANX_"))}
    evidence = {"source": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
        "commands": [], "python_tests": [], "native_tests": [], "outcome": "incomplete",
        "python_outcome": "not_run", "native_outcome": "not_run",
        "python": sys.version, "platform": platform.platform(),
        "connection_budget": {"database": 24, "runtime_processes": 2,
                              "per_process": 8, "admin": 2, "reserve": 6},
        "seed": "pg06-fixed-order-v1", "planned_race_repetitions": 20,
        "planned_fault_points": [
            "receipt-insert-before-commit", "real-COMMIT-tag-before-acknowledgement-and-HTTP",
            "phase-two-delete-after-durable-intent", "persisted-savepoint-failure-backoff",
            "second-dependency-refresh-batch", "PostgreSQL-immediate-restart",
            "sixteen-physical-connection-saturation", "schema-lock-timeout",
            "real-deadlock", "real-serialization-failure"]}
    files = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT).split(b"\0")
    manifest = sha256()
    for name in sorted(set(files) - {b""}):
        path = ROOT / os.fsdecode(name)
        if path.is_file():
            manifest.update(name + b"\0" + sha256(path.read_bytes()).digest())
    evidence["working_tree_sha256"] = manifest.hexdigest()
    password = secrets.token_urlsafe(32)

    def run(command, *, cwd=ROOT, log=None, check=True):
        record = {"argv": command, "outcome": "incomplete"}
        evidence["commands"].append(record)
        path = args.output / (log or f"command-{len(evidence['commands'])}.log")
        # pg_ctl's Windows child can inherit the handles even with -l. Files,
        # unlike PIPE/communicate, do not wait for the long-lived child at EOF.
        with path.open("w", encoding="utf-8") as output:
            result = subprocess.run(command, cwd=cwd, env=env, stdout=output,
                                    stderr=subprocess.STDOUT, timeout=900)
        record.update(returncode=result.returncode, outcome="failed" if result.returncode else "passed")
        output = re.sub(r"postgres(?:ql)?://\S+", "[redacted-postgres-url]",
                        path.read_text(encoding="utf-8", errors="replace").replace(password, "[redacted]"))
        path.write_text(output, encoding="utf-8")
        if result.returncode and check:
            raise RuntimeError(f"Acceptance command failed ({result.returncode}); see {log or 'prerequisite'}")
        return output.strip()

    temporary = None
    startup_attempted = started = stopped = False
    try:
        evidence["postgres"] = run([str(tools["postgres"]), "--version"])
        require_postgres17(evidence["postgres"])
        for name in ("pg_dump", "pg_restore"):
            evidence[name] = run([str(tools[name]), "--version"])
            require_postgres17(evidence[name])
        evidence["go"] = run([*go, "version"])
        temporary = TemporaryDirectory(prefix="phalanx-pg06-", delete=False)
        with temporary as directory:
            root = Path(directory)
            data, pwfile = root / "data", root / "password"
            pwfile.write_text(password, encoding="ascii")
            pwfile.chmod(0o600)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            run([str(tools["initdb"]), "-D", str(data), "-U", "pg06",
                 "--pwfile", str(pwfile), "--auth-host=scram-sha-256",
                 "--auth-local=scram-sha-256", "--encoding=UTF8", "--locale=C"],
                log="initdb.log")
            owner = secrets.token_hex(16)
            (data / "phalanx-test-owner").write_text(owner, encoding="ascii")
            # Keep fsync/full_page_writes/synchronous_commit at production defaults.
            with (data / "postgresql.conf").open("a", encoding="ascii") as config:
                config.write(f"\nlisten_addresses = '127.0.0.1'\nport = {port}\n"
                             "max_connections = 24\nunix_socket_directories = ''\n")
            try:
                startup_attempted = True
                run([str(tools["pg_ctl"]), "-D", str(data), "-l", str(root / "postgres.log"),
                     "-w", "start"], log="start.log")
                started = True
                env.update(PHALANX_TEST_POSTGRES_DSN=(
                    f"postgres://pg06:{password}@127.0.0.1:{port}/postgres?sslmode=disable"),
                    PHALANX_REQUIRE_POSTGRES_TESTS="1", PHALANX_TEST_PSQL=str(tools["psql"]),
                    PHALANX_PG_BIN=str(args.pg_bin.resolve()),
                    PHALANX_TEST_POSTGRES_DATA=str(data), PHALANX_TEST_POSTGRES_OWNER=owner,
                    PHALANX_TEST_PG_CTL=str(tools["pg_ctl"]),
                    PHALANX_TEST_POSTGRES_EVIDENCE=str(args.output.resolve() / "import-recovery"))
                server, admin = root / ("phalanx-server" + suffix), root / ("phalanx-postgres" + suffix)
                for binary, package in ((server, "phalanx-server"), (admin, "phalanx-postgres")):
                    run([*go, "build", "-trimpath", "-buildvcs=false",
                         "-ldflags=-X=main.revision=" + evidence["source"], "-o", str(binary),
                         "./cmd/" + package], cwd=ROOT / "server", log=package + "-build.log")
                env.update(PHALANX_TEST_SERVER=str(server), PHALANX_TEST_POSTGRES_ADMIN=str(admin))
                evidence["binary_sha256"] = sha256(server.read_bytes()).hexdigest()
                evidence["admin_sha256"] = sha256(admin.read_bytes()).hexdigest()
                run([*go, "test", "-count=1", "-json", "./internal/postgres/...", "./cmd/phalanx-postgres"],
                    cwd=ROOT / "server", log="native.jsonl", check=False)
                events = [json.loads(line) for line in
                          (args.output / "native.jsonl").read_text(encoding="utf-8").splitlines()
                          if line.startswith("{")]
                for event in events:
                    if event.get("Action") in {"pass", "fail", "skip"} and event.get("Test"):
                        evidence["native_tests"].append({
                            key: event[key] for key in ("Package", "Test", "Action", "Elapsed")
                            if key in event})
                if evidence["commands"][-1]["returncode"] or not evidence["native_tests"] or any(
                        row["Action"] != "pass" for row in evidence["native_tests"]):
                    evidence["native_outcome"] = "failed"
                    raise RuntimeError("Native required suite was empty, skipped or failed")
                evidence["native_outcome"] = "passed"
                evidence["synthetic_import_recovery"] = import_recovery_evidence(events)
                previous = dict(os.environ)
                try:
                    os.environ.clear()
                    os.environ.update(env)
                    sys.path.insert(0, str(ROOT))
                    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), "test_postgres*.py")
                    evidence["selected_python_ids"] = []

                    def collect(tests):
                        for test in tests:
                            if isinstance(test, unittest.TestSuite):
                                collect(test)
                            else:
                                evidence["selected_python_ids"].append(test.id())

                    collect(suite)
                    evidence["commands"].append({
                        "argv": [sys.executable, "-m", "unittest", "discover", "-s", "tests",
                                 "-p", "test_postgres*.py", "-v"],
                        "execution": "in-process unittest discovery with evidence result"})
                    with (args.output / "http.log").open("w", encoding="utf-8") as log:
                        EvidenceResult.records = evidence["python_tests"]
                        result = unittest.TextTestRunner(
                            stream=log, verbosity=2, resultclass=EvidenceResult).run(suite)
                    evidence["python_count"] = result.testsRun
                    evidence["python_outcome"] = "passed" if result.wasSuccessful() and result.testsRun else "failed"
                    if not result.wasSuccessful() or result.testsRun == 0:
                        raise RuntimeError("Required HTTP acceptance failed; see http.log")
                finally:
                    os.environ.clear()
                    os.environ.update(previous)
                evidence["outcome"] = "passed"
            finally:
                run([str(tools["pg_ctl"]), "-D", str(data), "-m", "immediate", "-w", "stop"],
                    log="stop.log", check=False)
                stop_code = evidence["commands"][-1]["returncode"]
                if stop_code == 0:
                    stopped = True
                else:
                    run([str(tools["pg_ctl"]), "-D", str(data), "status"],
                        log="stop-status.log", check=False)
                    stopped = evidence["commands"][-1]["returncode"] == 3
                    if started or not stopped:
                        raise RuntimeError("Owned PostgreSQL stop failed; inspect retained cleanup evidence")
    except BaseException as error:
        evidence.update(outcome="failed", failure_type=type(error).__name__)
        raise
    finally:
        try:
            if temporary is not None:
                if not startup_attempted or stopped:
                    temporary.cleanup()
                else:
                    evidence["retained_owned_cluster"] = temporary.name
        except BaseException as error:
            evidence.update(outcome="failed", failure_type=type(error).__name__,
                            retained_owned_cluster=temporary.name)
            raise
        finally:
            evidence["native_count"] = len(evidence["native_tests"])
            (args.output / "evidence.json").write_text(
                json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print(f"PostgreSQL acceptance: {evidence['native_count']} native cases, "
          f"{evidence['python_count']} Python tests passed")


if __name__ == "__main__":
    main()
