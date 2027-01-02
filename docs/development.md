# Develop Phalanx

## Run the tests

Build `server/cmd/phalanx-server` with the prepared Go environment, outside the checkout,
and set `PHALANX_TEST_SERVER` to that absolute binary path. Copy `server/assets` to its
sibling `assets` directory for deployment/package tests. Run localhost HTTP and persistence
tests with `python -m unittest discover -s tests -v`. Before opening or updating a PR,
run only the modules that cover the change, as [AGENTS.md](../AGENTS.md) describes.
Test modules import sibling fixtures, so use discovery with `-p test_intake.py`, not
`python -m unittest tests.test_intake`. Tests use standard-library unittest and locked
Python client/admin dependencies. Git fixtures set their own identity and use
`--git-dir`, requiring no global Git configuration.

The [CI workflow](../.github/workflows/ci.yml) defines the platform matrix, shards and
the required `Tests` aggregate; `python tests/shard.py INDEX COUNT` reproduces one shard
locally. CI passes `--timeout 900` so a hung shard dumps every thread's stack and fails
before the job limit cancels it and discards the log. When changing sharding or shared fixtures, compare shard runtimes and workflow
wall time against the baseline over three consecutive runs.

The blocking [Envelope probe](../tests/envelope_probe.py) drives mixed traffic against a
disposable SQLite store. Its outage injector retries exclusive lock acquisition without
holding a pending lock between attempts. The JSON separates acquisition time from the
actual outage; the fault window starts only once the exclusive lock is held.

### Real PostgreSQL concurrency and recovery

`python tests/postgres_acceptance.py --pg-bin <PostgreSQL-17-bin> --output <new-evidence-directory>`
builds the production binaries, runs native PostgreSQL and two-process HTTP acceptance
against its own disposable loopback cluster, then removes it. Never supply a live DSN or
use production data. PostgreSQL 17 tools, the prepared Go toolchain and the normal client
dependencies are prerequisites. For a prepared command prefix, repeat `--go-command` for
each argv element (use `--go-command=-File` for an argument starting with a dash). The
[acceptance matrix](pilots/postgresql-local.md) distinguishes local and CI coverage.

### Shared fixtures

HTTP tests run the real Go executable on isolated loopback sockets. Shared Git, HTTP,
writer, CLI and wait-deadline fixtures live in `tests/fixtures.py`, and PostgreSQL ones
in `tests/postgres_fixture.py`; test modules hold no shared fixtures. Register temporary
directories with `self.enterContext(TemporaryDirectory())` before starting a server so
cleanup stops the server before deleting its database.

The shift archive tests share one Go server and restore a clean SQLite database
before each case. The restore has a deadline if background writes keep SQLite
busy. Each case still gets its own writable Git remote.

`server/internal/sqlite/schema.sql` is the only SQLite DDL; `seed.sql` holds a new store's
singleton rows. `phalanx-server initialize` applies both, `internal/testdb` builds DDL-only
Go fixtures and Python HTTP tests create stores with `fixtures.initialize`.
`testdb.TestGoldenSchema` pins its digest and pragmas.

`tests/operator-create-fixture.html` exercises the real shell/client with mocked transport,
including owner connections (`?owner`) and tokenless local mode. The board, routes and
create browser fixtures run headless on the Windows CI runner through
`python tests/browser_fixtures.py` (standard library plus a local Chrome, Chromium or
Edge; `PHALANX_CHROME` overrides discovery); pass fixture file names to run a subset.
The default run skips [quarantined fixtures](flaky-tests.md#quarantine-convention); name one to run it.
The routes fixture waits for each new iframe document before installing its mocks, then
requires the real shell to mount navigation after its access check.
The board fixture runs the full scenario at 1920px and layout checks at each
`operator-board.css` width breakpoint and one pixel above it.
The owner create fixture runs at 800px and 1920px.
Their layout checks assume Windows (Segoe UI) font metrics. Never run fixture writes on
a production muster; HTTP tests do not recertify browser layout.

The public landing page at `/` (`server/assets/landing.*`) only links to `/operator/`.
Its script checks for a remembered owner token or a Google session via
`/operator/auth/session` and only relabels the sign-in button; it never sends either.
Its demo clips under `server/assets/landing/` are recorded from the real board code
with fictional data by `python scripts/landing-demo/record.py` (headless Chrome encodes
WebM and MP4; no ffmpeg), which also writes WebP posters and WebVTT captions.
`python scripts/landing-demo/record.py og` renders the social card. The README's looping
GIFs under `docs/media/` (not served or packaged) are cut from those clips by
`python scripts/landing-demo/gif.py`, which needs ffmpeg on PATH or in `FFMPEG` and
enforces 5 MB per GIF and 15 MB in total; adjust its `SEGMENTS` if a scene's timing changes.
Re-record both when the board UI changes noticeably, and keep demo data fictional.

## Route permissions and transactions

### Native Go server

The HTTP server lives in [`server`](../server/README.md); its packages are under
`server/internal`. Application and HTTP code must not import a storage driver or
`database/sql`; the SQLite and PostgreSQL backends implement `internal/storage`.
Reuse existing helpers and do not reimplement domain rules in clients.

- Never do network, provider or native-session work inside a transaction.
- Transaction callbacks are never automatically replayed.
- `storage.UnknownCommit` means the outcome is unknown: reconcile against the stored
  receipt before retrying.

Use the prepared checks prefix from `server` for `go mod verify`, `go build -trimpath
-buildvcs=false ./...`, `go vet ./...` and `go test ./...` (`-race` on Unix).
Release packaging checks are in [the server guide](../server/README.md#build-a-package).

### SQLite offline administration

Follow [AGENTS.md](../AGENTS.md) and decision 67 before adding schema changes; do not
add migrations or compatibility machinery without authorization. `sqlite.Initialize`
creates the canonical SQL in `schema.sql` transactionally on an empty database.
An existing database must have the expected application ID and a supported schema;
startup never replays schema history or rewrites records.

`phalanx-server upgrade` converts older canonical stores from `OldestUpgradableVersion`
onward, offline under the service lock. In one transaction it checks the DDL identity
before each step and applies the reviewed SQL for the next version from `upgrades/`.
It leaves a current store unchanged and refuses unsupported versions and non-canonical
historical layouts; use the [PostgreSQL importer](../server/internal/postgres/README.md#retained-26-import-variant)
for a retained-26 store. Take a backup first and follow the
[upgrade procedure](deployment.md#standing-authority-for-compatible-upgrades).
`testdb.SchemaAt(t, version)` derives released schemas from the current DDL, and
`TestGoldenSchema` verifies their pinned identities.

For the next additive version, update SQLite's `schema.sql` and its `user_version`,
add `upgrades/NNN.sql` (named for the destination version), and append the canonical
DDL identity to `schemaIdentities`. Add the matching PostgreSQL migration and follow
the [runtime grant requirements](../server/internal/postgres/README.md#roles-and-grants).
The importer uses the exact source identity to admit the store, then reads its logical
table inventory from the SQLite catalog. For a column addition, use `ALTER TABLE … ADD COLUMN …` and
copy SQLite's resulting `CREATE TABLE` DDL into `schema.sql` verbatim so historical
fixtures can reverse the change without losing the released schema's formatting.