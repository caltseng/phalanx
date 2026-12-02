import os
from pathlib import Path
from secrets import token_hex
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from test_bootstrap import ServerFixture
from timing import WAIT_SECONDS


class PostgresFixture(ServerFixture):
    database_count = 1
    required_tools = ("PHALANX_TEST_SERVER",)

    def setUp(self):
        super().setUp()
        source = os.environ.get("PHALANX_TEST_POSTGRES_DSN")
        self.admin = os.environ.get("PHALANX_TEST_POSTGRES_ADMIN")
        self.psql = os.environ.get("PHALANX_TEST_PSQL")
        if not source or not self.admin or not self.psql or not all(
                os.environ.get(name) for name in self.required_tools):
            if os.environ.get("PHALANX_REQUIRE_POSTGRES_TESTS") == "1":
                self.fail("Explicit disposable PostgreSQL DSN, native binaries and tools are required")
            self.skipTest("Disposable PostgreSQL/native tooling not selected")
        parsed = urlsplit(source)
        self.assertIn(parsed.hostname, {"localhost", "127.0.0.1", "::1"},
                      "PostgreSQL tests only use an explicit loopback disposable cluster")
        self.control_environment = {
            key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
        self.control_environment.update(
            PGHOST=parsed.hostname, PGPORT=str(parsed.port or 5432),
            PGUSER=unquote(parsed.username or ""), PGPASSWORD=unquote(parsed.password or ""),
            PGDATABASE=parsed.path.lstrip("/"),
            PGSSLMODE=parse_qs(parsed.query).get("sslmode", ["verify-full"])[0])
        self.databases = ["phalanx_test_" + token_hex(8) for _ in range(self.database_count)]
        for name in self.databases:
            self.sql(f'CREATE DATABASE "{name}" TEMPLATE template0 ENCODING \'UTF8\'',
                     control=True)
            self.addCleanup(self.sql, f'DROP DATABASE "{name}" WITH (FORCE)', control=True)
        self.dsns = [urlunsplit(parsed._replace(path="/" + name)) for name in self.databases]
        self.database, self.dsn = self.databases[0], self.dsns[0]
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def sql(self, statement, *, control=False):
        env = dict(self.control_environment)
        if not control:
            env["PGDATABASE"] = self.database
        result = subprocess.run([self.psql, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
                                input=statement, text=True, capture_output=True,
                                env=env, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, "Synthetic PostgreSQL fixture statement failed")
        return result.stdout.strip()
