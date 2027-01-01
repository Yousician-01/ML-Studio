# Verified Managed Provisioning Implementation Plan

> Use subagent-driven-development; no Git mutations, release creation or publication.

**Goal:** Rust-only trusted artifact acquisition, final-path managed Python provisioning, recovery and existing two-server launch.
**Spec:** User Commit04 attachment, existing release schema1/runtime schema1 and actual repository.
**Architecture:** Explicit --managed <release> + --trust-file <descriptor>. The descriptor is an independently trusted caller-supplied digest/length/location anchor (future versioned npm package supplies it). No floating catalog/latest, signatures or public trust infrastructure is claimed. Source and --runtime-root modes stay unchanged.

## Rulings / constraints
- Work on requested clean feature branch without commits/worktree mutations.
- Trust descriptor schema1: application_version,target,manifest:{location,sha256,bytes},artifact_base,allowed_hosts,development. Descriptor digest comes from outside downloaded release bytes. Production rejects dirty release manifests; development additionally requires --development and explicit MLS_STATE_HOME/home isolation.
- Managed homes below existing CLI state base: managed-v1 (production), managed-dev-v1 (development). Content cache downloads/<sha>/<filename>, releases/<version>/<target>/<manifest-sha-prefix20>/<unique-attempt16>/ final paths. Never move a venv, delete old runtimes or touch user data for recovery.
- Existing packaged-v1 installation.json remains sole active installation selection; add optional managed release binding. Resource-ready metadata does not replace workspace/migration readiness. Atomic installation-record replacement promotes selection after validation/migration and a readiness callback.
- OS-backed global managed provisioning lock serializes preparation/promotion/start; existing operation/workspace locks preserve actual supervision/database safety. Status/logs/abort never acquire/download/provision. OS releases stale process locks.
- Local and HTTPS acquisition share hash/length/cache checks. Production HTTPS/allowlisted hosts only; bounded redirects, retries/timeouts/size; explicit offline forbids all network. Development local candidate must remain explicit.
- Reuse current release artifact schema, packaged::load and packaged_install; runtime Python helpers ship in app and may be executed only after artifact verification. No build-time scripts/system Python/npm/build/Cargo at end-user runtime.
- Validate pinned Node24.13.0/native architecture and actual managed Python version/cp314/architecture/ssl/sqlite/venv. Offline pip installs exact hash-locked wheels then backend exactwheel and checks dependency+installedset/resource readiness.
- Preserve forward-migration backup rules; no automatic downgrade/rollback claim if DB changed.

## Tasks
- [x] Trust/release contract: descriptor + bounded strict release schema parsing, binding, kind/version/platform/runtime checks and focused adversarial tests.
- [x] Archive boundary: Rust ZIP/tar.gz extraction, embedded member integrity, inner wheel/lock binding, link policy and resource limits with malicious fixtures.
- [x] Cache/download boundary: bounded HTTPS/local streaming, hashes, cache atomicity/corruption/offline/retry/proxy/CA/cancellation tests.
- [x] Managed orchestration: final unique paths, journal/recovery/readiness, offline env setup, Node/Python checks, atomic selection integrated with existing registration and commands.
- [x] Real integration: trusted-digest dev descriptor and Commit03 artifacts, no system Python on production path, real servers/training/MLflow/inference, offline restart and preservation; failure/concurrency/crash cases.
- [x] Docs/CI/final review: trust provenance, migration limits, caches/progress/performance, native tests, no publication and explicit unavailable platforms.

## Ownership/interfaces
- Trust worker owns cli/src/release.rs and its tests. Trust::load(path,requested,development)->Trust; Trust.manifest descriptor has location/sha256/bytes. Release::parse(bytes,trust)->Release; Artifact records pubkind/filename/content_type/bytes/sha256. Release runtime_manifest uses packaged::Manifest. No source .5 CLIversion conflation.
- Archive worker owns cli/src/extract.rs and tests. extract_zip(source,destination)->inventory Vec<Member{path,bytes,sha256}> (source mustverified, newdest); extract_python(source,destination) allows pinned internal Unix links, no linksWindows. verify_wheelhouse(path,expectedlock)-> validatesrecords/sizes/requirements/innerwheels. Expose final directory verify_member_inventory for ready reuse if useful.
- Cache worker owns cli/src/acquire.rs and tests. Source localdir or trusted HTTPSbase from descriptor; Cache::new(root,offline,allowedhosts,ca)->Cache; obtain(location,&Expected)->PathBuf. Expected{filename,sha256,bytes}; separate readmanifest max1MiB. Agent proposes exactinterfaces early.
- Coordinator owns CLI flags/config/managed.rs, registration hook, Cargo deps/lock, integration harness, docs/CI. Agents request dependencies but do not edit shared Cargo.toml/main.rs.
