# ADR 0002: npm launcher with versioned local application runtimes

## Status

**Proposed.** v0.6 Commit 01 research and Commit 02 prepared-runtime implementation,
not a production installer or npm release. Windows-only runtime evidence does not certify the other targets.
`@ml-studio/cli` is a provisional name; availability and scope ownership are
unverified. No package, tag or release is published by this work.

## Date

2026-11-21

## Context

The intended user commands are `npm install -g @ml-studio/cli`, then `mls start`;
eventually `npx @ml-studio/cli start`. Node/npm may be prerequisites. Git, Rust,
system Python, manual venv creation, pip commands and separate server terminals
should not be necessary for the eventual managed installation.

The Rust CLI remains an installer/launcher/supervisor/diagnostics executable.
**FastAPI and Next.js remain two independent real servers.** npm must not embed,
replace, merge or reimplement their APIs, persistence, training or UI behavior.

### Verified current installation architecture

Inspection on `feature/v0.6.0-npm-distribution`, initially clean:

| Boundary | Actual implementation | Distribution implication |
| --- | --- | --- |
| CLI commands | `cli/src/main.rs`: install/start/abort/status/logs/doctor | Shutdown is `abort` or foreground Ctrl+C; no `stop` subcommand exists |
| Discovery | `config.rs`: ancestor checkout, explicit `--repo`, or remembered checkout; required source-tree files | A binary in an npm package alone cannot find a source-free application |
| State | User-local `ML Studio CLI` or `MLS_STATE_HOME`; installation key hashes the absolute checkout path | npm/npx cache paths must not become permanent installation identity |
| Installation | `install.rs`: external Python/Node detection, venv creation, editable `pip install -e .`, `npm ci --include=dev`, production build | End users currently need source and both prerequisites; Rust needed only for source bootstrap |
| Readiness | Source hashes, Next BUILD_ID, effective home/database/API and Alembic revision checks | Packaged mode needs manifest-based validation, preserving these protections |
| Backend | `runtime.rs`: venv Python runs `uvicorn mlstudio.main:create_app --factory` on loopback:8000 | Preserve factory, interpreter identity and separate Python process |
| Frontend | Node runs `node_modules/next/dist/bin/next start` on loopback:3000 | Current build is not standalone; bundled standalone entry needs explicit CLI support |
| Shutdown | Owned child handles, Windows Job Objects/Unix process groups, persisted process identity, nonce-based abort | npm must delegate lifecycle; a wrapper spawning servers itself would duplicate security logic |
| Data | Backend `Settings`: platformdirs `ML Studio`, or explicit home/database configuration | Keep Projects, CSVs, models, MLflow and configuration outside npm/cache payloads |
| Backend package | Hatchling packages `src/mlstudio`; Alembic/bridge assets are outside wheel; `db/revision.py` uses `Path(__file__).parents[3]/alembic` | Wheel-only startup fails even with migrations beside the app; resolver must be resource-aware |
| Frontend API | `NEXT_PUBLIC_API_BASE_URL` compiled into frontend | Runtime environment changes cannot retarget a prebuilt client; default port/prefix policy needs a decision |
| ML execution | Python subprocess uses `sys.executable`; generated source embeds runtime helpers and validates versions | Retain a real Python interpreter, dependencies and frozen source; do not freeze away subprocess support |
| Updates | Reinstall changed checkout; production-build and migration readiness marker; backup before pending migrations | Current in-place install is not an atomic application upgrade or auto-updater |

`cli/bridge.py` resolves `../backend/alembic.ini`. That config resolves migration
scripts relative to itself. The first relocated wheel startup failed because
`db/revision.py::required_heads()` searched `env/Lib/alembic` on Windows. The spike
stages real migrations there to exercise the unchanged API; this is a compatibility
workaround, not the recommended production resource location. These external assets
and the resolver must be addressed together. `Settings` reads `.env` relative to cwd;
packaged mode must deliberately resolve external configuration, not ship secrets.

The public CLI version is 0.5.0; Python/frontend package versions are independently
0.2.0. The local editable Python metadata was stale at 0.1.0 during the experiment;
the fresh wheel correctly identifies 0.2.0. Distribution manifests must bind actual
artifacts rather than trusting an arbitrary developer environment's app metadata.

`.github/workflows/cli.yml` builds Windows x64, Ubuntu 24.04 x64, macOS 15 ARM64 and
Intel CLI candidates and runs installer/two-server smoke checks. PR runs do not
upload binaries; manual runs retain candidates for seven days, not release assets.
`gh release view v0.5.0 --json tagName,isDraft,isPrerelease,assets` reported a
published pre-release with **zero attached assets**. A downloader cannot assume
that published CLI/application bundles already exist.

## Options considered

All options require a packaged application-root contract in Rust; wrapping the
current source-only installer unchanged does not remove the checkout requirement.

| Option | Prerequisites and install | Reliability/offline | Cost and limitations |
| --- | --- | --- | --- |
| A: npm wrapper + external Python | Node/npm + compatible Python; prebuilt Rust and frontend; create venv/install wheel | Small launcher; Python discovery, ABI/wheel availability and pip resolution vary; offline only with a full cached wheelhouse | Cheapest first implementation; does not meet the Node-only onboarding goal |
| B: managed Python + wheel install | Node/npm only; download exact verified CPython, create destination-local venv and install locked wheels | Controlled interpreter; more downloads, proxy/certificate and partial-install recovery paths; warm launch offline after complete provisioning | Better onboarding, but unresolved live dependency resolution is inappropriate for reproducibility |
| C: full platform runtime bundle | Node/npm only if host Node reused; prebuilt Rust, Python and Python dependencies, frontend and backend assets | Lowest first-launch variability; offline when all bundles are available | Largest platform artifacts, licenses/notarization/ABI matrix; ordinary venvs are not generally relocatable |
| D: hybrid B + prebuilt application assets/wheelhouse | Thin npm wrapper + Rust; prebuilt Next standalone/backend wheel/migrations; pinned managed Python and hash-locked wheels | Reuse immutable downloads; install environment at its final local path; offline after explicitly complete cache | Avoids end-user Git/Rust/frontend builds while retaining ordinary Python execution; requires a real artifact pipeline |

**Compressed and expanded sizes are different.** A small npm wrapper says nothing
about total runtime download/disk cost. See the experiment results below; no size
estimate here constitutes a tested managed-Python bundle. A fully self-contained
variant that also embeds Node is outside the initial npm path.

## Decision

Recommend **D**, subject to the follow-up validation gates below. Keep **A** as an
explicit advanced-user fallback, not the default onboarding claim. Do not implement
a production installer in Commit 01.

1. A dependency-light npm `bin` selects a verified platform Rust executable and
   delegates arguments/exit status without `shell: true` or server implementation.
2. Rust gains an explicit packaged-root mode alongside the existing source mode.
   Do not fabricate empty source directories to satisfy `validate_repo`.
3. Prebuild Next standalone output and include its `public` directory (including
   patched Monaco worker/licenses) and `.next/static`. Launch its real `server.js`
   with Node; the Rust supervisor still owns it independently of FastAPI.
4. Install a pinned CPython distribution and verified wheels in a versioned local
   runtime directory. Create the venv at its final path rather than moving a
   developer venv. Ship backend wheel, Alembic tree/config and CLI bridge/helpers.
5. No network work in npm lifecycle hooks. The eventual first explicit `mls start`
   can provision with progress and clear consent/error behavior; `mls install`
   remains available for preparation/offline validation. This behavior is proposed,
   not implemented by the spike.
6. Keep app release identity, component versions, manifest format, Python ABI,
   wheel versions and IR/result/generator identifiers distinct and recorded.

Next.js documents that standalone output includes a real minimal Node server and
traced dependencies; public/static assets must be copied separately.
[Next.js output documentation](https://nextjs.org/docs/app/api-reference/config/next-config-js/output).
Astral provides portable Python distribution metadata and license material, but
portability quirks and each native dependency still need validation.
[Python distributions](https://docs.astral.sh/python-build-standalone/distributions/),
[running distributions](https://github.com/astral-sh/python-build-standalone/blob/main/docs/running.rst).
Normal venvs are not portable archives; this prevents treating a copied developer
environment as a finished bundle. [Python venv](https://docs.python.org/3/library/venv.html).

### Proposed runtime layout

```text
npm prefix or npx cache/             # disposable, no user data
  @<verified-scope>/cli/bin/mls.cjs
  platform CLI package or verified executable

user-local ML Studio runtime cache/  # independent of npm cache and privileges
  downloads/<sha256>/               # complete verified archives only
  releases/<app-version>/<platform>/<content-id>/
    manifest.json
    python/                        # pinned CPython distribution
    env/                           # created at this final path
    app/backend/{wheel,alembic.ini,alembic/}
    app/frontend/{server.js,node_modules/,.next/,public/}
    app/cli/{bridge.py,node-signals.cjs}
  state/{current.json,locks/,logs/} # stable identity, not package-path hash

existing ML Studio workspace/       # same Settings precedence/default as before
  mlstudio.db
  projects/...
  mlflow/...
```

This layout is a proposal, not a newly frozen persistence contract. User-selected
external database/workspace paths remain supported. Next cache writes need a
deliberately writable location: an npm global prefix may be read-only. Keep
mutable Next caches outside verified immutable payloads or define an explicit
excluded cache subdirectory; do not invalidate payload hashes for normal cache
writes. [Next.js self-hosting](https://nextjs.org/docs/app/guides/self-hosting).

### Versioning and upgrade strategy

- Publish coherent app manifests pinned to immutable component/archive/wheel
  digests, lengths, CPython patch/ABI and validated Node range. No `latest` URL,
  floating dependency solve or silent source/build fallback.
- Component versions may differ (current CLI 0.5.0/backend 0.2.0); recorded IR and
  historical Run versions are not rewritten to match npm semver.
- Stage/verify application files in same-filesystem versioned directories before
  exposing a readiness marker. Create Python environments at the final unique
  version path and leave incomplete installs unselectable. Never replace live DLLs
  or mutate the currently running environment in place.
- Installation lock + version marker permit idempotent retry. A running supervisor
  must be stopped before migrations or changing the selected runtime. Use an atomic
  small pointer update only after all health/migration gates pass; Windows needs
  the existing CLI's native replacement discipline. Interrupted promotion must
  retain the previous valid selection. This has **not** been crash-tested here.
- Preserve default workspace discovery and explicit home/database settings. Require
  a backed-up, reviewed migration path; never silently select a new empty home.
- npm upgrade/uninstall changes launcher files, not Projects/artifacts or runtime
  history. Runtime cleanup must be separate and explicit. npx cache eviction must
  not remove installation state or user data.
- Retain old environments needed for historical code/models. Do not promise models
  trained under different sklearn/library versions will load in a new runtime.
  [scikit-learn persistence](https://scikit-learn.org/stable/model_persistence.html).
- No production auto-updater, automatic database downgrade or unattended rollback
  is included; those require separate review. Application rollback is not database
  rollback after a forward migration.

## Experimental results

The reproducible, private spike is in
[`experiments/npm-distribution`](../../experiments/npm-distribution/README.md).
Its build configuration is changed **only in an isolated copy**; production
Next.js config, Rust lifecycle, backend packaging and existing user data remain
unchanged. Generated files are under ignored `cli/target/` and named OS temporary
directories. The probe creates its own new workspace and refuses occupied ports.

Windows measurements and exact validation commands are recorded in that README.
The completed spike measured a 626,498-byte local npm tarball, 69,085,528-byte
standalone frontend (17,717,818-byte ZIP), and 442,578,490-byte dependency environment
excluding base Python. Across two verification passes, first process readiness was
4.032/7.992 seconds and restarted readiness 3.912/5.672 seconds after provisioning.
The synthetic Run and MLflow synchronization succeeded;
fresh-process inference also succeeded with backend imports disabled. These are
not full installer timings or managed-runtime portability certification.
Results must distinguish measured wrapper/frontend/environment footprints from
unmeasured CPython/full offline bundles and machine-cold performance.

Confirmed architectural blockers, independent of timing:

- Current Rust CLI rejects a source-free root; npm-to-Rust invocation is not yet
  source-free `mls start`.
- The wheel lacks Alembic assets and its read-only revision gate assumes a source
  location. The spike stages migrations beside the application **and** at the
  currently derived installed-module path. Production must resolve bundled
  resources explicitly rather than depending on a venv's parent-directory layout.
- `NEXT_PUBLIC_API_BASE_URL` is build-time configuration. The spike uses a dedicated
  build for ports 13000/18000; production default/custom port policy is not solved.
- The spike provisions from an existing external Python, not a downloaded managed
  Python. Its ordinary venv is built in place and never claimed relocatable.
- The first probe attempt incorrectly constrained the new wheel to stale local
  editable application metadata. The spike now constrains dependencies only;
  production requires release-generated locks, never developer `pip list` as policy.

## Security model

- No privileged npm install script, arbitrary command template, remote execution,
  shared global pip install or shell-based runtime discovery/download.
- HTTPS-only, allowlisted artifact hosts; inspect redirects, enforce maximum sizes,
  timeout downloads, hash while streaming, verify complete SHA-256 and lengths
  before extraction/execution. A hash inside a compromised package is not publisher
  authentication: review trusted publishing/provenance and authenticated manifests.
- Safe archive extraction must reject traversal, absolute paths, drive/UNC paths,
  symlinks/hardlinks, device files and archive bombs. Partial `.part` downloads and
  staging directories never become selectable runtimes. Corrupt cache entries are
  quarantined/re-fetched rather than executed. These downloader paths are not built.
- npm OS/CPU filtering/optional platform packages can avoid an all-platform payload,
  but missing optional dependencies must fail clearly (`--omit=optional`, proxies,
  blocked registry, unsupported libc); never silently execute a different target.
  [npm package metadata](https://docs.npmjs.com/cli/v11/configuring-npm/package-json/).
- Cold offline installation must say which verified assets are missing. Warm offline
  startup must not refresh manifests or resolve packages. Honor configured proxies
  and certificates; do not disable TLS verification as a recovery path.
- Preserve loopback binding, local-origin checks, disabled-by-default manual Python,
  owned-process cleanup and trusted-local-user limitations. Installed Python and
  joblib remain executable code, not a hostile-input sandbox.
- Use explicit payload allowlists: no `.env`, workspace DB, datasets, training
  artifacts, credentials or development caches in npm/release bundles. Retain all
  applicable Python/native/Node/Monaco third-party notices and signing obligations.

## Cross-platform strategy and limitations

| Target | Evidence in Commit 01 | Required artifact gate before claiming npm support |
| --- | --- | --- |
| Windows x64 | Local Windows 11/Python 3.14.2/Node 24.13.0 Rust + source-free assets spike | Managed Python artifact, no developer tools/system Python, clean-user install, Unicode paths, locked files, two-server Ctrl+C/abort |
| macOS ARM64 | Existing CLI matrix; PyPI metadata has scientific CPython 3.14 wheels | Native bundle on ARM64, deployment target, dylibs/OpenMP, signing/notarization/licensing, lifecycle smoke |
| macOS x64 | Existing Intel CLI matrix and scientific wheel metadata | Native Intel bundle, oldest declared macOS test, signing/notarization, lifecycle smoke |
| Linux x64 GNU | CLI job pins Ubuntu 24.04; scientific wheel metadata | Actual ELF symbol requirements for Rust/Python/extensions, complete wheelhouse and distro-level smoke |

Core scientific wheel filenames inspected through PyPI JSON metadata include
sklearn 1.9.1, NumPy 2.5.3, SciPy 1.18.1 and pandas 3.0.6 for all four targets.
For Linux, several use `manylinux_2_27`/`manylinux_2_28` tags. This does **not** prove
the complete runtime's libc floor; Rust linked on Ubuntu 24.04 may demand newer
symbols. Start with a tested Ubuntu 24.04 baseline, or deliberately build/inspect
against an older agreed baseline. Never infer combined compatibility from one
wheel. [PyPA platform tags](https://packaging.python.org/en/latest/specifications/platform-compatibility-tags/).

Defer Alpine/musl, Windows ARM64, Linux ARM64 and other architectures. Do not treat
emulation or a CI runner label as a certified packaged artifact. The selected
Python distribution must include required standard modules and native library
licenses; Windows embedding/minimal Python and executable freezing are not assumed
equivalent to the tested full CPython environment.

## Rationale and rejected alternatives

Hybrid distribution reuses the actual workbench and supervisor, removes source
build prerequisites and keeps large native dependencies out of the npm launcher.
Full per-platform application bundles remain a future offline optimization after
managed runtime/ABI validation. External Python is useful as an explicit fallback
but fails the minimal-onboarding goal. Rewriting in JavaScript or freezing backend
execution into the Rust process would break the architectural boundary and normal
Python subprocess/model assumptions. Static HTML export is not a substitute for
the current dynamic Next.js application and is not tested or proposed.

## Tradeoffs

More release engineering is required: native artifacts/locks for four targets,
trusted download infrastructure, licensing, disk cost, extraction safety and
retention of compatible historical runtimes. Security patches may require new
runtime versions. Startup is simpler for users only after these artifact gates
exist; this research is not proof of a finished Node-only installer.

## Consequences and implementation roadmap

1. **Commit 02 — packaged-root contract:** add explicit manifest/app-root discovery
   in Rust; preserve checkout mode; wheel+migration/bridge asset layout; stable
   state outside npm; correct backend `required_heads()` resource resolution.
   Tests: no checkout, no fake source directories, unchanged
   configured workspace, local stop/abort semantics. Decide whether `stop` is an alias.
2. **Commit 03 — reproducible runtime artifacts:** per-platform dependency locks and
   binary-only wheelhouses; pinned managed CPython metadata/hashes; standalone builds
   with worker/static assets and controlled API endpoint; license inventory and
   first native smoke artifacts. Decide Node policy and minimum OS/libc floors.
3. **Commit 04 — verified provisioning:** reviewed HTTPS/extraction/cache/lock design,
   interrupted-install recovery, readiness markers, same-filesystem selection and
   migration backups. Explicit proxy/offline/corruption and live-upgrade tests.
4. **Commit 05 — npm delegation:** verify namespace ownership, platform executable
   delivery and missing-optional-dependency handling; no lifecycle downloads;
   install-global and npx tests in clean users without Rust/Git/Python. Both real
   servers remain owned by Rust, with exit codes/signals preserved.
5. **Commit 06 — cross-platform acceptance and onboarding:** cold/warm and disk
   measurements for actual release artifacts, persisted old Projects/Runs/models,
   uninstall/cache eviction behavior, signed/reviewed artifacts and user docs.
   Publication requires a separate explicit release action.

Open decisions: package ownership, artifact host/trust root, direct Python archive
versus pinned uv-assisted provisioning, fully offline wheelhouse delivery granularity,
Node versions, custom API endpoints/ports, stable CLI state transition and historic
runtime retention policy. No auto-update policy is accepted by this ADR.

## Commit 02 implementation evidence

Status remains **Proposed**. Explicit `--runtime-root` (conflicting with `--repo`)
now accepts the strict prepared-runtime schema described in
[distribution-runtime.md](../distribution-runtime.md). Source discovery/installation
keeps its existing behavior. Packaged install only validates/registers prepared
Python/backend/Node/frontend resources and applies existing backed-up migrations.
No `stop` alias, downloader, provisioning, new supervisor or version coupling was
introduced. The installed backend remains non-editable; FastAPI and standalone
Next run as separate children of the existing Rust lifecycle.

The backend wheel includes actual migration resources. A single resource resolver
serves revision readiness and CLI migrations, replacing Commit 01's venv-parent
workaround. The explicit resource setting wins; wheel resources and a verified
source tree are fallback modes. State uses `packaged-v1`, independent of application
root; source state is neither moved nor merged. Root relocation requires explicit
registration, retaining external workspace/database and a Python env at its fixed
location. First transition from remembered source requires explicit home selection.
Missing previously registered databases fail instead of creating empty replacements.

Local Windows x64 evidence: real standalone JS/CSS/Monaco assets, production Rust
start/status/logs/doctor/abort, synthetic CSV/Project/training Run, MLflow sync,
frozen-source model loading/fresh inference, restart persistence, foreground console
signal shutdown and asset-root relocation with unchanged venv. Tests use disposable
state/data outside the checkout; the Commit 01 compatibility migration tree was
removed before execution. Source smoke runs separately in an isolated checkout copy.

This closes the local prepared-root feasibility gate, not distribution acceptance.
The manifest SHA detects declaration changes only; payload authentication, complete
locks/wheelhouses, managed CPython, Node delivery, native ABI/minimum OS validation,
license inventory, clean-user npm tests and macOS/Linux runtime acceptance remain
open. API URL is a declared compile-time build contract, not runtime retargeting.

## Commit03 artifact implementation

Status remains Proposed. Build-only tooling now defines strict release-artifact
schema1 separately from packaged-root schema1. Native CLI/application/wheelhouse
ZIPs bind approved marker-correct Python wheel locks, independent component versions,
pinned CPython archive metadata, byte lengths and SHA256s. Frontend standalone is
an opt-in build for the declared fixed API endpoint; the source workflow is retained.

The native matrix is extended for build/verify/offline managed-env acceptance, with
manual-only artifact retention. Local evidence and remaining native-platform gates
are documented in [the build guide](../runtime-artifacts.md). No independent full
build byte-reproducibility, provenance authentication or public release is claimed.
Managed interpreter component licensing and native/copyleft source obligations need
manual review. Verified provisioning, trusted manifest delivery, extraction/cache
promotion, clean-user npm and broader platform acceptance remain open.

## Commit04 managed provisioning

Status remains Proposed. An independently supplied local trust descriptor pins exact
release manifest bytes/version/target; the future versioned npm package can deliver
that anchor. No signature service or public catalog is claimed. Production rejects
dirty candidates; explicit development mode requires isolated state.

Rust-only local/HTTPS acquisition, content cache, bounded native extraction and
final-path Python preparation reuse existing packaged registration, migration backups
and process supervision. packaged-v1 installation.json remains selection authority,
with optional managed release binding. Readiness checks full immutable file/link
inventory; retries retain failed/historical attempts and never delete workspaces.

See [provisioning architecture and limitations](../runtime-provisioning.md). Native
CI and public trust delivery, interpreter/security/licensing and OS/ABI acceptance
gates remain explicit. No npm publication, auto-update or database downgrade is added.
