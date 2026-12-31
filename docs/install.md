# Install Phalanx

This guide sets up a **new** install: it creates tokens, a database, client configuration and repository trust. To restart or resume an install that already exists, follow [Resume an existing install](resume.md) instead. Keep its files and credentials unchanged.

[Run your own Phalanx](self-host.md) lists every per-owner value this setup asks you to supply.

## Choose and record your muster directory

The server reads `PHALANX_DB` and its tokens from the environment. Direct `shift` and
`reconcile` support explicit `--config` paths (the reconciler also needs `--state`), or the
optional [per-user muster locator](configuration.md#direct-muster-discovery-and-status):
`--home`, then `PHALANX_HOME`, then `~/.phalanx/muster.json`. It only finds existing
configuration; it never creates or migrates state. Pick one muster directory now and record
these in a private local runbook outside the repository:

- the muster directory and the Phalanx checkout and virtual environment you run from;
- the absolute `PHALANX_DB` path;
- the API base URL and port;
- where the owner, runner and GitHub tokens are stored (a password manager or other private store, never the repository);
- the reconciler config path, scratch directory and stable reconciler ID;
- the validation policy path, if any;
- the shift config, charter, Captain wake schedule and keeper schedule.

New installations default to `~/.phalanx_muster`. Choose a path that does not exist yet;
do not create it until you choose a setup path below. Keep the database, client configs, reconciler scratch
directory and validation policy there, outside every mapped checkout. Explicit existing
locations, including existing `phalanx-muster` homes, are honored and must not be renamed
under running workers. [Resume an existing install](resume.md) uses the recorded runbook.

## Install the package

Use a verified [Go server package](../server/README.md#build-a-package) with the Python
CLI/Captain/writer/reconciler and offline admin. Install Python tooling below and extract the reviewed
Go package with its unchanged `assets` beside the binary. Record both revisions/digests.
Repository defaults do not prove an existing installation runs that package/revision.

Use CPython 3.14 for deployment and pilot runs. Phalanx supports CPython 3.12 and later.
The CLI, native sessions and reconciler run on Windows, macOS and Linux; CI tests all three.
For Windows Python setup, use the first code block in the
[README quickstart](../README.md#quickstart-local-source-preview), then activate with
`.\.venv\Scripts\Activate.ps1`. The rest of that quickstart is a disposable source preview,
not part of this durable package installation; continue below with stored credentials.
In a POSIX shell on macOS or Linux, install the Python tooling from the repository root:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.lock -e .
```

The `python -m phalanx` commands in these docs are the same in either shell once the virtual environment is active. Examples use Windows paths such as `C:\phalanx-runner` for the runner state directory and `C:/enlistments/example` for a checkout. On macOS or Linux use paths such as `~/phalanx-runner` on the command line and absolute paths such as `/Users/you/src/example` in JSON config. Set environment variables with `$env:NAME = "value"` in PowerShell or `export NAME="value"` in a POSIX shell. On macOS, configure checkout and state paths with their exact on-disk letter case.

If the machine cannot reach PyPI, install from a local wheel directory with `python -m pip install --no-index --find-links <wheel-dir> -r requirements.lock -e .`. The lock file pins client/admin runtime dependencies; package metadata keeps compatible ranges. There is no Python `server` extra or conformance lock. Retain a verified previous Go package for current-data rollback.

## Choose standalone or managed setup

In either PowerShell or a POSIX shell, choose **one** path before creating the muster
directory or initializing a database:

- **Standalone foreground server:** Continue with [Create credentials and start the server](#create-credentials-and-start-the-server).
  `phalanx-server initialize` creates the SQLite database and its parent directories.
- **Managed local installation:** Skip the standalone commands. Follow
  [New installation](deployment.md#new-installation): run `deploy init` first, then
  configure the generated files, initialize the database and start the managed server.
  Return here to [check health and credentials](#check-health-and-credentials).

Never delete or empty an existing muster directory to switch paths.

## Create credentials and start the server

The following installation uses the default **SQLite** mode. For an isolated
local **PostgreSQL 17** installation, use the
[container clean-start procedure](../server/containers/README.md): it requires
an existing Linux-container Docker Engine and Compose, not Google tooling.
Its state directory/volume must be new; never mount an existing muster.
For a prepared native PostgreSQL database, select the
[foreground configuration and verified offline admin](configuration.md#local-storage-modes)
instead. Deployment templates default to SQLite; select PostgreSQL explicitly in
`private.env` as described there. Nothing converts an existing store.

Generate the owner and runner tokens **once** and store them privately where your runbook says. In PowerShell:

```powershell
$musterHome = Join-Path $HOME ".phalanx_muster"
if (Test-Path -LiteralPath $musterHome) { throw "Muster home already exists: $musterHome" }
$env:PHALANX_OWNER_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:PHALANX_RUNNER_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:PHALANX_DB = Join-Path $musterHome "db\phalanx.sqlite3"
$env:PHALANX_LOCAL_BOARD = "1"
& "C:\packages\reviewed\phalanx-server.exe" initialize
if ($LASTEXITCODE -eq 0) {
    & "C:\packages\reviewed\phalanx-server.exe" --host 127.0.0.1 --port 8000 --assets "C:\packages\reviewed\assets"
}
```

In a POSIX shell:

```sh
muster_home="$HOME/.phalanx_muster"
if [ -e "$muster_home" ] || [ -L "$muster_home" ]; then
    printf 'Muster home already exists: %s\n' "$muster_home" >&2
else
    export PHALANX_OWNER_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
    export PHALANX_RUNNER_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
    export PHALANX_DB="$muster_home/db/phalanx.sqlite3"
    export PHALANX_LOCAL_BOARD=1
    /opt/phalanx/reviewed/phalanx-server initialize &&
        /opt/phalanx/reviewed/phalanx-server --host 127.0.0.1 --port 8000 --assets /opt/phalanx/reviewed/assets
fi
```

Replace the example muster and package paths with your recorded paths. If initialization
fails, stop and inspect the error; do not delete existing state to retry. `phalanx-server initialize`
is offline new-store administration: it requires an absolute `PHALANX_DB`, creates
the binary's current schema under the shared service lock and refuses every existing file.
The server requires an existing supported database and never creates, migrates or restores one;
convert a supported older canonical store offline with `phalanx-server upgrade` (see
[SQLite offline administration](development.md#sqlite-offline-administration)).
Use one authoritative server per database and local storage.
Arrange HTTPS before exposing the API beyond loopback. See [Configuration](configuration.md)
for settings, including local-only `PHALANX_LOCAL_BOARD`. Direct writers have no timed lease expiry.

## Check health and credentials

From a second shell, call `Invoke-RestMethod http://127.0.0.1:8000/health` (or `curl http://127.0.0.1:8000/health`). This public probe checks database access. Send `Authorization: Bearer <token>` to `GET /v1/owner/status` or `GET /v1/runner/status` to verify each credential. Each probe requires its matching token. The server returns 401 for missing or invalid credentials and 403 for the other role.

Give each client its own token and the API base URL. Rotate tokens by replacing the environment values and restarting the server, then update every client and your private store.

## Register repositories and file work

With `PHALANX_OWNER_TOKEN` set in the client shell:

```powershell
python -m phalanx register example https://github.com/example/project.git
python -m phalanx intake example "Review the test coverage" --target report --key test-coverage-1
```

See [Work items](work-items.md) for intake targets, GitHub issue import, answering questions and the operator board.

## Set up the execution host

The host runs native Captain/writer sessions and the reconciler. Prepare:

1. **A stable reconciler ID** and private scratch directory outside mapped checkouts.
2. **A reconciler config**, such as `C:/muster/reconciler.json`, containing `base_url`, `reconciler_id` and repository checkout/base mappings. Keep native launching and runtime project settings in the Captain's shift config. See [Configuration](configuration.md#reconciler-config).
3. **`PHALANX_RUNNER_TOKEN`** in Captain/reconciler command environments and **`PHALANX_GITHUB_TOKEN`** for GitHub observation. Native writers use their own configured Git/GitHub credentials.
4. **A validation policy** defining required ready checks so the reconciler can verify ready delivery, plus optional trusted local checks that raise flags rather than gate direct work. Write it as described in [the validation policy guide](validation-policy.md) at an absolute path outside every checkout. Configure each writer repository's prepared `checks_environment` separately in the shift config.
5. **Standing repository trust** in the worker runtime, below.

Fetch the desired origin branch into each mapped checkout before the first muster.

### Pilot checks on Windows x64

From a reviewed Phalanx checkout, provision both pilots in a new directory under the
Captain's writable checks root, outside all checkouts and worktrees:

```powershell
& .\scripts\provision-pilot-checks.ps1 -Destination 'C:\muster\envs\pilots-py3.12.10-node22.24.0'
```

The script pins the [CPython 3.12.10 NuGet package](https://www.nuget.org/packages/python/3.12.10)
to its NuGet catalog SHA-512 and the [Node.js 22.24.0 Windows x64 ZIP](https://nodejs.org/dist/v22.24.0/SHASUMS256.txt)
to its upstream SHA-256. It copies the checks wrapper so the installed commands do not
depend on the provisioning checkout. The web shim invokes the provisioned Node and
its bundled npm CLI directly, not the user's `PATH` or a global npm installation.
The reviewed web lockfile has no dependencies, so its prepared dependency tree starts empty.

Copy the two printed `checks_environment` values into the corresponding existing
`repositories` entries of the Captain's active shift config. Keep the existing checkout,
base branch and other mappings unchanged. For `phalanx-pilot-web`, leave `npm_dependencies`
unset or set it to `prepared_environment` so launch does not install in the writer worktree.
Confirm a **new** writer kickoff for each pilot names its configured prefix. From the
corresponding pilot worktree, append:

| Pilot | Check arguments |
| --- | --- |
| `phalanx-pilot-py` | `-m unittest discover -s tests -v` |
| `phalanx-pilot-web` | `test` (the shim invokes `npm`) |

This does not replace the required GitHub checks; web CI still runs `npm ci` before `npm test`.
If the web lock changes, use the usual [prepared npm refresh](npm-provisioning.md#prepared-checks-refresh)
without changing the Captain's shared runtime selection. Use CI if refresh needs a different
runtime or the prepared tree does not match. Do not copy the old stamp or install
dependencies in a writer worktree. To refresh a runtime or the copied wrapper,
review the pins in the provisioning script, provision into a new directory, verify both
commands, then update only the two config values. Keep the old paths while any active
writer's kickoff still references them.

### Onboard a repository in one step

Once the config has `base_url` (and `validation_policy`), run:

```powershell
python -m phalanx onboard registered-repo-id --config captain.json --state C:\muster\onboarding `
  --remote https://github.com/owner/example --checkout C:/enlistments/example
```

It registers the remote with the server (with `PHALANX_OWNER_TOKEN`; otherwise it verifies the registration), clones the checkout when it is absent or empty and verifies its origin and base branch (default: origin's HEAD), writes the verified checkout and base into the supplied Captain config, and adds a validation policy entry whose `ready_checks` list the CI that reported on the base branch tip (with `PHALANX_GITHUB_TOKEN`). Copy the verified checkout/base mapping into `reconciler.json` and include the matching validation-policy entry before expecting reconciliation. A running reconciler reloads valid repository mappings at the start of each pass, so onboarding does not require restarting it; the new mapping is observed on the next pass. An execution without a mapping produces a deduplicated actionable error while mapped repositories continue. A malformed or partially written config is not applied; the reconciler retains its last valid config and reports the config path for repair. Changes to other reconciler settings require a safe operator-controlled restart. The new entry leaves `local_checks` unset for you to fill in or set to `[]`. The command never overwrites an existing registration or validation entry and preserves other mapping fields. It prints each step as `done`, `ok`, `missing` (with the action) or `manual`, and exits 1 until nothing is missing. Rerun it to verify. Owner trust stays manual. Set `session_workspace` once for the shared worktrees folder in the shift config if your runtime uses a workspace (such as the Copilot app). Codex and Claude Code launch from worktree paths and don't need it.

For GitHub.com remotes, onboarding uses `PHALANX_GITHUB_TOKEN` to verify **Automatically
delete head branches**. It does not change repository settings. GitHub only exposes
[merge settings](https://docs.github.com/en/rest/repos/repos#get-a-repository) to
appropriately authorized credentials (Contents: write for a fine-grained token). If the
observation token cannot see the setting, supply a suitable `PHALANX_GITHUB_TOKEN` just
for the onboarding invocation; leave the standing observation token unchanged. When the
setting is disabled, `head_branch_deletion` reports `missing` and prints the command for
a repository admin to enable it. Rerun onboarding to verify the change. GitHub removes
head branches after merge; you can restore a deleted branch from its PR.

For PR delivery, configure `reconciler.json` and trusted validation separately from
Captain pickup. Start the reconciler with that configuration; later repository additions
are picked up at the next pass without restarting it.

### Grant repository trust once

Grant the Captain's runtime standing access to each mapped checkout before the first muster. A runtime that gates a repository on owner trust prevents a worker from running until trust is granted. For Copilot CLI path trust, choose "trust for future sessions" once per checkout, or add the checkout's path to the `trustedFolders` array in `~/.copilot/config.json` ([Copilot CLI configuration](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/configure-copilot-cli)). The GitHub Copilot app also has a per-project repository trust card: the owner must approve it in the project's session even when the path is already trusted in runtime configuration. For direct sessions, approve the configured shared worktrees project (`session_workspace`); do not register a separate project for each worktree.

Only the owner grants trust; a Captain or worker never edits it. The Captain inspects runtime-reported repository trust immediately after launching or finding a writer session and on every wake. A pending trust approval is a visible owner blocker with the runtime's reason and an owner notification, not a stopped or failed writer. The Captain retains the same writer/session without relaunching, continues unrelated work, and resumes it after the runtime confirms owner approval.

## Start the first muster

With the server up, start the [reconciler and Captain](direct-path.md). Configure the shift
charter, shared worktrees workspace and per-repository checks environment. Start a native
Captain chat using the text printed by `python -m phalanx shift prompt captain`; the CLI
prints instructions, it does not create that chat. Attach its five-minute wake, which backs off
to at most two hours while idle, and the
keeper's thirty-minute schedule through the runtime. The Captain launches registered
native writers. The [architecture map](architecture.md) distinguishes these sessions
from the API service and independent reconciler.

Record in your runbook how you started each piece. From now on, use [Resume an existing install](resume.md) after a restart or reboot.
