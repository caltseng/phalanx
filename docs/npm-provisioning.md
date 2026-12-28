# npm launch provisioning

Before first writer registration, `shift launch` runs `npm ci --ignore-scripts`
for worktrees with a root `package-lock.json`, including development dependencies.
The Captain host needs Node.js 20+, npm on `PATH`, and registry access; npm runs
under Node's permission model. An install error stops launch; fix it and retry. Launch
replays and existing writer worktrees are not reinstalled. Without a lockfile, npm
is not invoked.

A mapping with `checks_environment` defaults to `npm_dependencies: "prepared_environment"`,
preserving the [operator-prepared npm wrapper](direct-path.md#prepared-checks-environments)
and supporting dependencies that require Git or lifecycle scripts. Set `npm_dependencies`
to `"local"` when the mapped checks command uses worktree-local npm dependencies.
Writers never install dependencies themselves.

## Prepared checks refresh

The Captain rotates through one environment per maintenance pass (on wake or the
focused heartbeat after filling capacity), keeping its place across handoffs and
deferring maintenance when there are writers to launch. This applies to environments mapped to the documented
[`& "<absolute path to checks.ps1>"` shim](direct-path.md#prepared-checks-environments)
for registered repositories with a ready checkout and an existing `lock.sha256`.
Give each repository a separate environment outside its checkout and writer worktrees.
Other checks prefixes and worktree-local installs are unchanged.

The wake fetches the configured base branch and compares its root `package-lock.json`
to the prepared stamps and checks for required package manifests and executable
shims; no lockfile means no npm refresh. For a new hash or incomplete install, it runs
`npm ci --ignore-scripts` from the exact base manifest and lockfile and publishes the
result in an adjacent `<environment>.phalanx-npm` directory. Reserve that sibling path,
make the parent writable by the Captain and keep the paired .phalanx-npm-owner files with their
directories. Refresh does not replace the legacy environment. A matching npm v1
lockfile can still use an operator-prepared install, but automatic repair requires
modern install metadata. For local npm dependencies, refresh stages only regular,
tracked lowercase `vendor/*.tgz` files from the same Git commit, verified against
the lockfile's SHA-512 integrity. It does not read them from the checkout.

Automatic refresh never runs dependency lifecycle scripts as the Captain. Root install hooks
and unrecognized dependency install hooks cannot be refreshed automatically. The Windows x64
recipes below are the exceptions to rejecting a lockfile that declares install scripts, not
exceptions to `--ignore-scripts`. For a missing or changed Playwright browser set,
use [`phx provision-playwright`](#provision-playwright-on-windows-x64) in the original
environment. For initial setup, use an empty `lock.sha256` to enable refresh, or
prepare the dependencies separately and stamp the base lockfile hash.
A managed sibling must have its `managed-checks.json` alongside the lock stamp. It records
the Node ABI when required, candidate approval, and the Playwright descriptor and installed
browser executables when present. Keep the metadata with its tree; older managed trees
without it are refreshed on the next maintenance pass. Do not manually edit a stamp
to approve different browser revisions.
A failed refresh leaves one non-gating Captain flag, retries on later wakes, and clears
the flag on recovery. Writers use repository CI when no prepared stamp matches.

### Provision Playwright on Windows x64

Run the Playwright installer **as the operator, not from a Captain or writer session**.
Review the current origin base lockfiles and obtain `playwright-core` at the exact
locked version from the approved registry, verifying its lockfile integrity. Use a
separate operator-owned scratch installation and a new, empty browser cache. On
ChurchTree, use the base root lockfile and check that any nested `playwright-core`
entries (including in `trainyobrain/make-10`) use the same `browsers.json`. Managed
refresh refuses differing descriptors.

```powershell
$core = '<operator scratch>\node_modules\playwright-core'
$sourceCache = '<operator scratch>\ms-playwright'
$env:PLAYWRIGHT_BROWSERS_PATH = $sourceCache
& '<trusted Windows x64 Node.js>\node.exe' "$core\cli.js" install
if ($LASTEXITCODE -ne 0) { throw 'Playwright browser installation failed' }
```

Run the import on the prepared-checks host from the trusted Phalanx installation.
Use the per-repository private environment that contains `lock.sha256` and
`checks.ps1`, not its `.phalanx-npm` sibling. Wait for any local checks using that
cache to finish before replacing it.

```powershell
phx provision-playwright --environment '<prepared environment>' `
    --descriptor "$core\browsers.json" --cache $sourceCache
```

The import runs no Playwright code. It copies the matching browser directories into
`ms-playwright` and writes an explicit browser baseline that takes precedence over
any older legacy install. It requires the full default Windows browser set, including
Chromium's separate headless shell and the Windows dependency helper. An incomplete
cache is rejected before the existing cache is replaced. The command does not edit
lock stamps or run npm. A later Captain wake retries refresh and clears the flag on
success. Until then, or if only a browser subset is available, use repository CI.

### Nested npm projects

In the private checks environment, create `nested-npm-projects.txt` with one
repository-relative directory per line. Use lowercase letters, digits, hyphens and
underscores and `/` between path components. Blank lines are ignored. For ChurchTree:

```text
trainyobrain/make-10
```

Keep the existing `checks_environment` mapping and have its shim delegate to the
updated tracked wrapper. If the repository needs a different Node.js installation
from the Captain's default `PATH`, put the absolute directory containing Node and
npm in `node-runtime.txt` in the same private environment. For ChurchTree, use the
provisioned Node 24 directory. Both refresh and the Windows shim use that
installation without changing the machine's `PATH`.

The base must track regular `package.json` and
`package-lock.json` files at the root and in every configured directory. The Captain
installs each project separately from the same verified commit, with
`npm ci --ignore-scripts` and the same integrity and completeness checks as the root.
It publishes them together; a failed nested install leaves the previous tree intact.

The wrapper requires matching root and nested lock hashes from one managed tree,
then temporarily copies all of its dependency trees into their respective worktree
directories. Run `npm run ci` through the usual shim from the worktree root. For
ChurchTree this covers the `--with-trainyobrain` build and `test:make-10`; no writer
install or second shim is needed. The pinned Windows x64 recipe supports ChurchTree's
`esbuild@0.28.2` and its matching `@esbuild/win32-x64` tarball. The existing managed
Playwright browser requirements still apply to the root and any nested project.

### Heartbeat on Windows x64

1. Once the Captain runtime includes these recipes, keep the Heartbeat `checks_environment`
   mapping and `prepared_environment` mode. Update its private `checks.ps1` to preserve the
   host Node.js PATH selection and delegate to the [tracked wrapper](direct-path.md#prepared-checks-environments)
   from the adopted runtime. Create an empty `lock.sha256` in that environment to opt in;
   never copy a writer's installed dependencies or stamp a tree that has not been verified.
2. The Captain can refresh the verified base on a maintenance pass. `esbuild@0.25.12` uses the
   lockfile's `@esbuild/win32-x64@0.25.12` binary directly; the recipe checks both SHA-512 lock
   integrity pins and requires the executable to be present after npm installs it. Darwin-only
   optional `fsevents@2.3.3` must be absent on Windows. The shim rejects native trees built
   for a different Node platform or ABI. The shim uses the same validated Node executable
   for both the ABI probe and npm, including when npm has its own adjacent Node executable.
3. For `better-sqlite3` 12.9.0 or 12.9.1, use Windows x64 Node ABI 115 (Node 20)
   for both the Captain's refresh and the checks shim. Stage the original upstream
   release asset for the **exact** lockfile version in the private environment's
   `prebuilds` directory. For example, for 12.9.0:

   ```powershell
   gh release download v12.9.0 --repo WiseLibs/better-sqlite3 --pattern 'better-sqlite3-v12.9.0-node-v115-win32-x64.tar.gz' --dir '<environment>\prebuilds'
   ```

   The recipe checks the published archive SHA-256, reads only the known `.node` member,
   verifies its checksum before publishing, and never invokes the package installer or a compiler.
4. Provision and verify Playwright browsers only when the Heartbeat lockfile and CI require
   them. When CI uses installed Edge instead, there is no Playwright browser stamp.
   After the maintenance pass publishes the matching tree, run `npm run typecheck` and a
   focused test through the mapped Heartbeat shim from the prepared worktree. If the
   registry is unreachable, use CI and restore HTTPS access or use an operator-approved
   package source before retrying.

### A reviewed branch lockfile

The Captain or operator reviews a pushed branch's root and configured nested
`package.json` and `package-lock.json`,
including exact package versions, sources and integrity. To authorize provisioning, write
`reviewed-candidate.json` in the *private checks environment*, not in the repository:

```json
{"branch": "phalanx/example", "head": "<full lowercase Git commit SHA>"}
```

Maintenance fetches the named branch from the registered origin and requires that exact head.
It builds from the tracked Git blobs in scratch, never from a writer checkout. The result
uses the separate `<environment>.phalanx-npm-candidate` sibling and the wrapper selects it
only when its branch and exact head still match the approval and the worktree locks
match the published hashes. With nested projects configured, the worktree must also
be on the approved branch at that exact commit. The current base tree remains available.
There is one candidate slot per environment; changing or removing the approval makes the old
slot unavailable to the wrapper. Review and approve a new exact head when its dependencies
change. Running local checks does not grant PR approval or waive CI.
