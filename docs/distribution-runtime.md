# Prepared packaged runtime contract (v0.6 Commit 02)

This is a maintainer runtime interface, not a published npm installer. The Rust CLI
still supervises two independent servers: the installed FastAPI backend and the
prebuilt standalone Next.js frontend. It does not embed either server.

## Selection and preparation

Source mode is unchanged: discover a checkout, use `--repo`, or use the remembered
source checkout. Source `install` prepares an editable environment and builds the
frontend. Keep that checkout available. Packaged mode is **explicit**:

```text
mls --runtime-root <application-root> --python <prepared-python> --home <workspace> install
mls --runtime-root <application-root> start
mls --runtime-root <application-root> status
mls --runtime-root <application-root> logs
mls --runtime-root <application-root> doctor
mls --runtime-root <application-root> abort
```

`--runtime-root` conflicts with `--repo`; directories are never reinterpreted
automatically. All packaged commands require the flag, including subsequent starts.
Packaged `install` validates/registers an **already prepared** environment, performs
the existing offline backup/migration flow, and records readiness. It never installs
dependencies or runs pip, npm, Cargo or a frontend build. `start` revalidates and
does not migrate. Missing/incompatible prerequisites fail with diagnostics.

Build/install the non-editable backend wheel and standalone frontend ahead of time.
Python's exact version, backend distribution version, backend runtime requirement
versions, Node major, frontend package version and assets are checked. This is not
a full native-library/ABI test or a cryptographic integrity check. Node must also
satisfy the existing CLI minimum (22.13.0). Explicit `--python`/`--node` selections
are trusted local executables; never register untrusted packages or binaries.

## Schema 1

`manifest.json` is strict JSON, at most 64 KiB; unknown fields are rejected. Example
for the Windows acceptance fixture (application, CLI and component versions are
independent):

```json
{
  "schema_version": 1,
  "application_version": "0.6.0",
  "os": "windows",
  "arch": "x86_64",
  "python": {"executable": "env/Scripts/python.exe", "version": "3.14.2"},
  "node_major": 24,
  "backend": {
    "version": "0.2.0", "factory": "mlstudio.main:create_app",
    "resources": "app/backend", "port": 18000
  },
  "frontend": {
    "version": "0.2.0", "entry": "app/frontend/server.js", "port": 13000,
    "api_base_url": "http://127.0.0.1:18000/api/v1"
  },
  "control": {"bridge": "app/cli/bridge.py", "node_signals": "app/cli/node-signals.cjs"}
}
```

OS identifiers are `windows`, `linux`, `macos`; supported combinations remain
Windows/Linux x86_64 and macOS x86_64/aarch64. The host must match. Ports are distinct
and nonzero. The factory is fixed. API prefix is `/api/v1`; `api_base_url` must be
exactly `http://127.0.0.1:<backend-port>/api/v1`.

`NEXT_PUBLIC_API_BASE_URL` is compiled into the frontend. The manifest declares that
build contract; it cannot retarget the bundle. The artifact producer must build
with the declared URL. Validation rejects declaration/port disagreement, but does
not prove arbitrary JavaScript obeys it. Rebuild coherent assets to change ports;
startup environment variables cannot repair an incompatible client bundle.

```text
application-root/
  manifest.json
  env/                       # optional location of prepared environment
  app/backend/alembic.ini
  app/backend/alembic/        # env.py and nonempty versions/*.py
  app/frontend/server.js
  app/frontend/package.json
  app/frontend/node_modules/ # actual standalone Next dependencies
  app/frontend/.next/        # BUILD_ID and nonempty static assets
  app/frontend/public/monaco/# worker, LICENSE and ThirdPartyNotices.txt
  app/cli/bridge.py
  app/cli/node-signals.cjs
```

Paths are portable slash-separated relative paths: no empty/dot/parent components,
backslashes, colons, controls or trailing dots/spaces. Canonical resource paths and
recursive application/control trees must remain inside the root, including links
and Windows junctions. A missing manifest Python path is allowed structurally so an
explicit/saved external `--python` may be used; registration still requires a real
prepared interpreter. This supports **asset relocation**, not moving an ordinary
venv. No downloaded content is trusted/authenticated by these structural checks.
The recorded manifest SHA-256 detects declaration changes; it is not a payload hash.

## Resources, lifecycle and data

One backend resolver supplies both revision discovery and bridge migration:
absolute `MLSTUDIO_RESOURCE_ROOT`, otherwise wheel `mlstudio/_resources`, otherwise
a verified development checkout. Hatchling includes the real Alembic tree and ini
in the wheel. An incomplete explicit tree fails; it does not silently fall back.
Packaged CLI sets the explicit tree to the manifest backend resources. No files
are placed beside a venv to mimic a source layout. A wheel-only backend also has
its bundled migration resources available without this CLI override.

The supervisor uses the existing identity checks, locks, readiness loop, logs,
Windows Job Objects/Unix process groups and bounded shutdown. Both servers bind
127.0.0.1. `start` runs Python in isolated mode and Node `server.js`; packaged backend
cwd is external CLI state, avoiding a payload `.env`. CORS must include the declared
frontend origin (supplied by default unless explicitly configured). Status uses
recorded session ports. Status/logs/abort remain available if package resources
have disappeared; they do not execute incomplete payloads or kill unrelated PIDs.

Packaged state uses `<CLI-state-base>/packaged-v1` independently of application or
npm cache location. `MLS_STATE_HOME` overrides the existing platform-local base.
Source state keeps its checkout-path hash and remembered checkout record. State,
workspace and configured database must be outside the payload. Existing backend
home/database settings still apply; registration saves the resolved home.

A remembered source install requires explicit home selection on first packaged
registration; configurations are never silently merged. Stop all writers first.
Registration refuses a changed workspace/database or a missing previously recorded
database. Use a separate `MLS_STATE_HOME` for an intentional independent install.
Unchanged registration preserves record contents/timestamps. Asset-root/manifest
changes require explicit registration; the same state/workspace is retained.
Old runtimes and historical data are not deleted. Back up data before transitions.

## Reproduction and limits

Build the CLI and current backend wheel, install the wheel without editable mode
in the prepared environment **at its final location**, and stage genuine standalone
assets built for the manifest URL. Commit 01's marked disposable fixture can be
reused after replacing its wheel and removing only its obsolete `env/Lib/alembic`
workaround. Do not use a real user workspace for the smoke.

```powershell
cargo build --manifest-path cli/Cargo.toml --locked
.\backend\.venv\Scripts\python.exe -m pip wheel --no-deps --wheel-dir cli/target/wheels ./backend
# Install that wheel into the designated disposable prepared env, not backend/.venv.
.\backend\.venv\Scripts\python.exe cli/packaged_smoke.py --binary cli/target/debug/mls.exe --prepared-runtime <marked-Commit01-temp-root>
.\backend\.venv\Scripts\python.exe cli/smoke.py --binary cli/target/debug/mls.exe
```

The source smoke installs/builds in its checkout; run it from an isolated checkout
copy to protect a developer's active frontend build. Both smokes refuse occupied
ports. Packaged smoke stages outside the repository, uses disposable data/state,
checks assets, real training/MLflow/fresh inference, repeated registration/start,
missing-database protection, abort/foreground signal and asset relocation with the
venv fixed. Failure evidence is retained; successful temporary smoke data is removed.

Only Windows x64 has real packaged acceptance evidence. macOS/Linux remain
unverified. Managed Python, locks/wheelhouses, native ABI floors, authenticated
downloads/extraction, Node delivery policy and clean-user npm onboarding are later
milestones. No downloader, published npm package, auto-update, rollback or new
application behavior is included here. ADR 0002 remains Proposed.

## Reproducible artifact builds

Commit03 tooling assembles this unchanged runtime contract from locked wheels and
standalone assets. See [artifact schema/build guide](runtime-artifacts.md) and
[security/licensing review](development/v0.6-artifact-security.md). The old marked
Commit01 fixture remains a historical smoke input; new artifact smoke uses a fresh
hash-pinned managed interpreter and offline wheelhouse instead.

## Managed preparation

Commit04 [managed provisioning](runtime-provisioning.md) consumes trusted release
artifacts and then reuses this prepared-runtime contract. Explicit --runtime-root
continues to validate/register prepared resources without provisioning.
