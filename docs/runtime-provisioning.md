# Managed runtime provisioning (v0.6 Commit04)

The Rust CLI now acquires and prepares the existing packaged application. FastAPI
and standalone Next.js remain independent servers owned by the same supervisor.
Source mode and explicit `--runtime-root` prepared mode keep their commands.
Nothing publishes packages/releases, updates automatically or deletes old runtimes.

## Trust comes before downloads

`--managed <exact-release>` requires an independently trusted `--trust-file` for
install/start. No floating latest lookup or fallback release exists. The descriptor
pins the exact manifest SHA256 and byte length, application version, host target,
artifact source and exact allowed HTTPS hosts. The release then pins every artifact.

The descriptor must arrive through a channel already trusted independently of the
artifact server. The private [npm launcher](npm-launcher.md) implements bundled
versioned descriptor delivery; production metadata/publication remain unconfigured.
Downloading a manifest and trusting its own newly computed digest is **not** publisher
authentication. Current manual mode treats the explicitly supplied local descriptor
as the caller's trust assertion. There is no production catalog, signature service,
private signing key or automatic trust discovery in this milestone. Protect the
local descriptor and CLI state from other users; same-user malicious filesystem
control is not a separate security boundary.

Descriptor schema1 (placeholders below are not a published release):

```json
{
  "schema_version": 1,
  "application_version": "0.6.0",
  "target": "windows-x64",
  "manifest": {
    "location": "https://artifacts.example/0.6.0/windows-x64/release.json",
    "sha256": "<independently trusted 64 lowercase hex characters>",
    "bytes": 4633
  },
  "artifact_base": "https://artifacts.example/0.6.0/windows-x64/",
  "allowed_hosts": ["artifacts.example"],
  "development": false
}
```

Local manifest/source paths are also supported, resolved relative to the trusted
descriptor. Remote artifacts are obtained only by joining declared safe filenames
to this independently supplied base; arbitrary URLs inside release metadata are not
used for acquisition. Unknown schemas, changed bytes, version/target substitution,
inconsistent component/runtime metadata and dirty production candidates fail.

A dirty candidate needs BOTH descriptor `development:true` and CLI `--development`,
plus explicit isolated `MLS_STATE_HOME` and initial disposable workspace selection.
Development cache/runtime namespaces differ from production. This is not a way to
label an unpublished candidate as production-trusted. Clean CI artifacts can also
be exercised through the explicit development harness without claiming publication.

## Commands

```text
mls --managed 0.6.0 --trust-file <trusted-descriptor.json> --node <node-executable> --home <workspace> install
mls --managed 0.6.0 --trust-file <trusted-descriptor.json> start
mls --managed 0.6.0 --trust-file <trusted-descriptor.json> --offline install
mls --managed 0.6.0 --trust-file <trusted-descriptor.json> --offline start
mls --managed 0.6.0 doctor
mls --managed 0.6.0 status
mls --managed 0.6.0 logs
mls --managed 0.6.0 abort
```

For a locally built candidate, make the descriptor's locations local paths and set
`development:true`. Use its reviewed build evidence for the digest/size, then select
explicit disposable state and workspace locations:

```powershell
$env:MLS_STATE_HOME = "C:\Temp\mls-candidate-state"
mls --managed 0.6.0 --trust-file .\candidate-trust.json --development --node "C:\Program Files\nodejs\node.exe" --home "C:\Temp\mls-candidate-workspace" install
mls --managed 0.6.0 --trust-file .\candidate-trust.json --development --offline start
mls --managed 0.6.0 --development doctor
mls --managed 0.6.0 --development abort
```

Doctor/status/logs/abort never acquire artifacts or provision. Doctor can validate
the already registered digest without reopening the original source. Existing
process identity/nonce and ownership checks remain authoritative. Managed flags
conflict with `--repo`, `--runtime-root` and arbitrary `--python` selection.

Node remains external: pass its real executable with `--node`; the npm wrapper
passes `process.execPath`. The CLI checks native architecture and the exact
versions with acceptance evidence in the release (currently 24.13.0). It does not
claim all Node24 patches are tested. Inherited NODE_OPTIONS/NODE_PATH are removed
from managed server launches. GitPython is configured for absent Git; no Git,
system Python, Rust, npm or frontend build tool is needed by production provisioning.

## State and cache

The base is existing `MLS_STATE_HOME`, otherwise the platform-local ML Studio CLI
state directory. Source checkout hashes remain unchanged.

```text
<CLI-state-base>/
  packaged-v1/
    installation.json          # sole active selection, optional managed binding
    config.json                # workspace/prerequisite preferences
    session.json, logs/        # existing supervision state
  managed-v1/                  # managed-dev-v1 in explicit development mode
    downloads/<sha256>/<filename>
    state/provision.lock
    releases/<version>/<target>/<manifest-sha-prefix20>/<unique-attempt16>/
      release.json, manifest.json
      python/, env/, app/, wheelhouse/
      expected-distributions.json
      journal.json, ready.json
    last-operation.json
```

Digest prefixes are directory buckets only; full SHA256 identities remain in the
trusted release, readiness and installation records. Attempts are created with
create-new semantics and never overwrite a colliding path. Short directory names
leave room for Windows native DLL paths; unusually deep custom state roots can
still fail native-library validation before registration.

Verified archives and final installed environments are separate. The environment
is created at its final unique path and NEVER relocated. A failed attempt remains
for diagnosis; retries create another path and reuse verified artifacts. There is
no automatic historical/cache deletion. Workspace/database must not overlap managed
runtime/download storage. Explicit source-to-packaged workspace selection remains
required where the existing source configuration would otherwise be ambiguous.

The existing packaged installation record is the active selection, not an additional
competing current.json pointer. Its managed binding records release/target/digest
and development mode. A ready marker is written after runtime and migration checks,
then existing atomic installation-record replacement selects the runtime. Unselected
ready attempts can be reused; incomplete attempts are never selected.

Readiness records hash the complete immutable runtime tree, including directories
and link topology. Extra startup files such as .pth cause rejection before Python
execution. The explicitly mutable frontend .next/cache and .next/server/route-cache
directories and installer journal/report records are excluded; cache links/reparse points are rejected. Each reuse verifies
the installed tree and exact stored trusted manifest, not just the existence of a
marker. A valid prepared runtime starts without acquisition even if download sources
are unavailable. Corrupted cache entries are quarantined, not executed.

## Acquisition and extraction

Production transfers use verified TLS, exact host allowlists and at most 3 redirects;
downgrades, credentials and fragments are rejected. Requests have 10-second connection
and 300-second total transfer budgets, at most 3 transient attempts, length/1 GiB
artifact limits and streaming SHA256. Unique .part files are never cache hits;
verified bytes are synced then published atomically. OS-backed per-content locks
serialize cache writers and recover when their owner exits. HTTPS_PROXY/NO_PROXY,
native certificate roots and additive `--ca-cert <PEM>` support configured networks.
TLS verification cannot be disabled. Offline mode forbids network attempts but can
consume local artifacts and verified cache entries. Logs omit proxy credentials and
request URLs; progress reports stages, verified sizes and cache hits.

ZIP and gzip/tar validation happens before extraction into new owned destinations:
member inventories/hashes, traversal, absolute/device paths, conflicts, links/special
files, 100k-entry/4 GiB expansion limits and gzip completion are checked. Standard
wheel RECORDs and exact wheelhouse lock/requirements are independently verified.
The exact Certifi public CA bundle is allowed; private keys remain forbidden.
Pinned Windows Python has no links. Inspected foreign archives have internal file
links, which are resolved as contained regular-file copies; directory links, cycles
and escapes fail. Linux preserves legitimate case-distinct terminfo names; Windows
and macOS reject case-fold collisions. Inspection is not native execution evidence.

The managed interpreter's version, ABI, architecture, standard GIL, ssl/sqlite/venv
and ctypes are checked. Only exact approved wheels are installed using no-index,
no-deps, binary-only and hash-locked requirements. Backend wheel bytes are bound to
the release/application archive. pip check, exact distribution-set verification,
non-editable import location, native NumPy/pandas/SciPy/scikit-learn/MLflow imports
and real migration-resource resolution must pass.
Bootstrap pip comes from the pinned interpreter's own ensurepip wheel and is checked
against ensurepip.version(); it is not downloaded from PyPI during provisioning.

## Concurrency, recovery and database boundary

An OS-backed managed provisioning lease covers preparation, promotion and supervised
start. Concurrent requests fail clearly rather than deleting locks. Existing
operation/workspace locks also guard registration and database ownership. A live
installation is not mutated. Status/logs/abort remain usable without the lease.
Process death releases locks even though lock files remain.

Failures before promotion retain previous selection; configuration records are
compensated if final selection publication fails. Resource corruption causes refusal
and a new preparation attempt, never execution of mismatched bytes. Local test hooks
MLS_PROVISION_FAIL_STAGE and MLS_PROVISION_PAUSE_STAGE operate only with explicit
development mode; they are for deterministic fault/process-interruption acceptance.

Existing offline migration backups/readiness remain in force. A forward migration
and runtime selection are NOT a distributed transaction. If migration succeeds but
startup later fails, do not assume the old app understands the new database. No
automatic downgrade/rollback occurs: preserve backups, inspect diagnostics, use a
compatible runtime or perform explicit offline recovery. User workspaces are never
removed to recover provisioning.

## Reproduction and release limits

```powershell
cargo build --manifest-path cli/Cargo.toml --release --locked
backend/.venv/Scripts/python.exe cli/managed_smoke.py --binary cli/target/release/mls.exe --artifacts cli/target/distribution/local-candidate-v2 --report cli/target/distribution/managed-acceptance.json
```

The Python test harness may use developer tooling, but copies the CLI outside the
checkout and removes developer tools from its production PATH. It tests fresh
provisioning, real servers/Run/MLflow/inference, unavailable-source offline restart,
failed promotion preserving selection, concurrent refusal, real process death and
stale-lock retry while retaining historical data/runtimes. Native CI uses its clean
candidate directory with the same harness. Source and prepared-runtime checks remain
separate. Reports label local copying separately from network performance and do
not invent unmeasured peak temporary disk use.

Windows native results and performance are recorded in the
[provisioning evidence](development/v0.6-provisioning-evidence.md).
Linux/macOS native CI remains required. Public trust-descriptor delivery, interpreter
security-patch/component-license review, MPL/LGPL corresponding-source obligations
and minimum OS/ABI acceptance remain release gates. Provisioning does not resolve
those gates. No npm launcher/publication, auto-update or generalized rollback is
implemented. ADR 0002 remains Proposed.
