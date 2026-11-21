# npm distribution feasibility spike (v0.6 Commit 01)

An **unpublished, private experiment**, not a user installer. Package/scope names
are placeholders; no registry ownership is asserted. This does not make
`npm install -g @ml-studio/cli` a supported installation command yet.

See [ADR 0002](../../docs/decisions/0002-npm-distribution-runtime.md) for the source
audit, alternatives, security model, platform strategy and proposed next commits.
The Rust CLI and the two independent Python/Next.js servers remain unchanged.

## Files and purpose

- `mls.cjs`: no-dependency Node-to-Rust delegation, fixed package-local artifact
  containment, platform check, exact SHA-256/length verification, argument and
  exit-status delegation without a shell. No download or server implementation.
- `pack.mjs`: stage a **new** private local package with the supplied compiled CLI,
  component version, digest, size and platform. No registry queries/publication.
- `probe.py`: bounded Windows feasibility runner. Uses existing Node/npm and a
  Python capable of building the backend wheel. It builds an isolated frontend
  copy, creates an external fresh non-editable Python environment, stages migration
  assets, installs a local npm tarball, and starts the actual two servers outside
  the checkout on **127.0.0.1:13000/18000**. Existing ports must be free.

The runner creates a new directory below ignored `cli/target/` and a named
`mlstudio-v06-runtime-*` OS temporary directory. It refuses an existing work path,
does not install globally, never discovers/kills unrelated PIDs, and stops its own
  server trees in `finally` using captured process identity and the existing psutil
  dependency. Existing user data and CLI state are not read or
modified. The generated dependency constraints reproduce the local scientific
environment for the spike; **they are not a production lockfile**.

## Exact reproduction commands

From the repository root with the documented development prerequisites installed:

```powershell
cargo build --manifest-path cli/Cargo.toml --locked --offline --release
cargo test --manifest-path cli/Cargo.toml --locked --offline
node --check experiments/npm-distribution/mls.cjs
node --check experiments/npm-distribution/pack.mjs
backend/.venv/Scripts/python.exe -m ruff check experiments/npm-distribution/probe.py
backend/.venv/Scripts/python.exe -m ruff format --check experiments/npm-distribution/probe.py
backend/.venv/Scripts/python.exe experiments/npm-distribution/probe.py --work cli/target/v06-distribution-poc2
git diff --check
```

Choose a new `--work` path on repeat runs. Cached Rust dependencies are required
for `--offline`; use the established online Cargo build if the cache is empty.
The probe uses pip/network access for the isolated wheel build and binary-only
dependency installation, constrained to installed dependency versions. It finds
`npm-cli.js` alongside the selected Node runtime and invokes npm through Node,
without shell command construction. This npm layout is a stated spike prerequisite.

Its npm commands are equivalent to:

```powershell
node experiments/npm-distribution/pack.mjs cli/target/release/mls.exe <NEW-STAGING-DIR>
npm.cmd pack <STAGING-DIR> --ignore-scripts --pack-destination <WORK-DIR>
npm.cmd install --prefix <DISPOSABLE-CONSUMER> --offline --ignore-scripts --no-audit --no-fund <LOCAL-TARBALL>
node <INSTALLED-PACKAGE>/bin/mls.cjs --version
node <INSTALLED-PACKAGE>/bin/mls.cjs --help
node <INSTALLED-PACKAGE>/bin/mls.cjs --repo <SOURCE-FREE-APP-ROOT> status
```

The last command **must fail** with the current checkout-only CLI. This is a
negative feasibility result, not an installer bug to bypass with dummy source
directories. The runner repeats local installation and tests tamper rejection.

The frontend copy alone gets `output: 'standalone'` and a tracing root. Its actual
`npm run build`/Monaco preparation runs normally with API base baked for port 18000.
Only standalone output, `.next/static` and `public` are copied into the relocated
frontend; application `src`, TS configuration and dev dependencies are not shipped.

The backend is built with `python -m pip wheel --no-deps`, installed into a new venv
with `pip install --only-binary=:all: -c <CONSTRAINTS> <WHEEL>`, then checked with
`pip check`. Its import location must be under that new environment. The existing
Alembic tree/config are staged separately because the wheel does not contain them.
The existing `required_heads()` resolver also expects the scripts at a path derived
from the installed module (`env/Lib/alembic` on Windows). The spike copies the real
scripts there too; this is a measured packaging workaround, not production design.
The actual startup commands, from the external temporary directory, are:

```text
<NEW-ENV-PYTHON> -I -m alembic -c <APP>/backend/alembic.ini upgrade head
<NEW-ENV-PYTHON> -I -m uvicorn mlstudio.main:create_app --factory --host 127.0.0.1 --port 18000
HOSTNAME=127.0.0.1 PORT=13000 node <APP>/frontend/server.js
```

Environment syntax on the last line is descriptive; the cross-platform runner
passes an explicit environment dictionary. It never moves an existing venv.

## Evidence recorded by the probe

`results.json` records measured byte counts and elapsed seconds. The probe checks:

1. Private npm tarball install/reinstall without registry access or lifecycle scripts;
   real Rust version/help, rejected corrupt payload and rejected source-free root.
2. Relocated Next HTTP response plus emitted JS/CSS and local Monaco worker responses.
3. Real wheel-based FastAPI health and real Alembic upgrade of a new SQLite database.
4. Synthetic binary Project → CSV → target/Pipeline → generated Code → real Run.
5. Successful scikit-learn execution and local MLflow synchronization, frozen source
   byte equality, then fresh-process joblib loading and two raw-input predictions.
6. Restart of both servers with the Project retained; local npm uninstall leaves
   the managed model bytes unchanged outside the package location.

This is HTTP/API and asset feasibility evidence, not browser visual acceptance,
all-task regression certification or an existing-user upgrade test.

## Measured results (Windows x64, 2026-11-21)

The resumed probe completed successfully. Initial measurements are retained in
`cli/target/v06-distribution-poc2/results-initial.json`; final cleanup/shim
verification is in `results.json` in the same ignored work directory.
It served 11 frontend assets including the local Monaco worker; the synthetic
Run reached `SUCCEEDED` and MLflow `SYNCHRONIZED`. A further focused inference
check disabled all backend imports and still produced two raw-input predictions
from the model and its frozen generated module. Both disposable servers were stopped.

| Component | Compressed bytes | Expanded/logical bytes | Boundary |
| --- | ---: | ---: | --- |
| Private npm wrapper + Windows Rust CLI | 626,498 (~0.60 MiB, tar/gzip) | 1,465,715 (~1.40 MiB) | No application, Python or dependencies |
| Standalone frontend + public/static assets | 17,717,818 (~16.90 MiB, ZIP) | 69,085,528 (~65.89 MiB) | External Node required |
| Fresh Python environment with runtime dependencies | 147,992,359 (~141.14 MiB, ZIP footprint only) | 442,578,490 (~422.08 MiB) | Excludes base CPython; **not a relocatable venv bundle** |
| Backend wheel | 179,641 (~0.17 MiB) | Included in installed environment above | Excludes dependencies/migrations |

| Operation | Initial pass seconds | Final verification seconds | Measurement boundary |
| --- | ---: | ---: | --- |
| Local npm tarball install into a fresh consumer | 1.273 | 2.732 | Offline, no scripts, no global prefix |
| Same local tarball reinstallation | 1.194 | 1.637 | Existing consumer; does not provision application dependencies |
| First two-server process readiness in each pass | 4.032 | 7.992 | Already installed/migrated, after the failed startup investigation |
| Restart two-server readiness | 3.912 | 5.672 | Project retained, normal filesystem caches |
| Complete first provisioning/build | Not retained | Not measured | Preparation completed across interrupted attempts; no invented aggregate timing |

Frontend compilation/typechecking succeeded twice in the isolated copy; the
successful preparation logged 9.9 s compilation and 7.8 s TypeScript work. Those
are partial build-phase timings, not total build/install time. Backend `pip check`
reported no broken requirements. Rust unit tests: **6 passed**. Full backend and
frontend regression suites were not rerun: no production execution code changed.

The environment ZIP measurement used Python `zipfile.ZipFile(..., ZIP_DEFLATED)`
over the existing disposable environment. It is only a storage-cost measurement;
moving this environment is not a supported distribution mechanism. Its inference
follow-up was `<TEMP>/env/Scripts/python.exe -I <TEMP>/inference.py <FROZEN_SOURCE> <MODEL>`
with an import hook rejecting `mlstudio` imports. Generated Python remained byte
identical to the frozen Run source.

## Measurement boundaries and limitations

Timings use
Windows 11, Python 3.14.2, Node 24.13.0/npm 11.6.2 and Rust 1.99.1. File sizes are
logical sums, not allocated filesystem blocks. ZIP compression is DEFLATE and is
not directly comparable with npm tar/gzip compression.

The runtime requires the **existing external CPython base installation** as well as
Node/npm. It does not yet prove the Node-only goal or a downloadable managed Python.
Environment size excludes that base Python installation, Node and download caches.
First/warm process-start times include HTTP readiness of both servers after
provisioning/migration, with normal OS caches; no reboot-cold measurement is claimed.
Backend installation used a mixture of cached and downloaded wheels; no pristine
network benchmark or full offline backend installation is claimed.

Only Windows x64 is exercised. Existing four-platform Rust CI and cross-platform
scientific wheel metadata do not certify these new application bundles elsewhere.
No complete managed-runtime archive, authenticated downloader, archive extractor,
production npx lifecycle/signal behavior, proxy/offline recovery matrix, crash-safe
upgrade or rollback is implemented or certified. The CLI wrapper's checksum catches
corruption; a checksum shipped alongside a malicious binary is not authentication.

All generated data here are synthetic. Work files and temporary environments are
retained for review, not committed. See the printed `outside` path in `results.json`.
After inspecting results, stop any remaining **owned** probe process before manually
removing those exact generated directories. Do not delete your real ML Studio
workspace or CLI state. No automated cache/data cleanup feature is introduced.

## Failure observed during investigation

The first run (`cli/target/v06-distribution-poc`) built the standalone frontend and
wheel, then pip correctly rejected a constraint taken from stale local editable
`mlstudio==0.1.0` metadata against the new `0.2.0` wheel. The probe now pins only
dependencies and installs the actual built application wheel. No developer
environment was reinstalled or silently repaired. This reinforces the requirement
for release-generated locks/manifests rather than arbitrary developer metadata.

The second run completed preparation but wheel-based backend startup failed at
`db/revision.py::required_heads()`: migration scripts were sought under `env/Lib`
rather than the separately staged application assets. The probe now stages the
real scripts at that expected path. It was resumed against its own marked
temporary runtime without rebuilding/reinstalling completed components:

```powershell
backend/.venv/Scripts/python.exe experiments/npm-distribution/probe.py --work cli/target/v06-distribution-poc2 --prepared-runtime <PRINTED-TEMP-RUNTIME>
```

`--prepared-runtime` accepts only a named temporary directory with this probe's
ownership marker matching the work path. It is not a production recovery command.
Preparation timings from the interrupted run were not retained; resumed results
must not be described as fresh end-to-end installation timings.
