# Packaged Runtime Contract Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development or executing-plans. No commits, pushes, tags or publication.

**Goal:** Real source-free FastAPI/standalone Next.js startup through the existing Rust supervisor, preserving source mode and user data.

**Architecture:** Explicit `--runtime-root` conflicts with `--repo`; no implicit reinterpretation. A strict manifest describes an already-prepared local runtime. Shared lifecycle consumes mode-aware paths and ports. One backend resource resolver serves revision checks, bridge and wheel resources.

**Tech Stack:** Existing Rust/serde, Python/Alembic/Hatchling, real Next standalone output.

**Spec:** User Commit 02 attachment and Proposed ADR 0002; actual implementation takes precedence.

## Constraints and rulings

- No downloader, auto-updater, new supervisor, dependency upgrades or `stop` command.
- Work on the requested existing feature branch; initial tree is clean. No branch switch/worktree mutation.
- Structural validation only; authenticated/content-addressed provisioning is later work.
- Packaged mode only uses a prepared Python environment. `install` validates and registers it, checks consistency and applies the existing backed-up migration flow; never pip/npm/build.
- Manifest schema 1: `application_version`, `os`, `arch`, `python:{executable,version}`, `node_major`, `backend:{version,factory,resources,port}`, `frontend:{version,entry,port,api_base_url}`, `control:{bridge,node_signals}`. Unknown fields rejected. Factory fixed to `mlstudio.main:create_app`.
- All manifest paths use portable relative components, stay inside canonical root, including symlink/junction resolution. Explicit saved/CLI `--python` may select a trusted environment outside the root, enabling app-asset relocation without moving a venv.
- Ports come from the declared build contract; API URL must be exactly `http://127.0.0.1:<backend-port>/api/v1`. Packaged Settings must agree. Default source ports remain 3000/8000.
- State key `packaged-v1` under existing CLI state base is stable across app/npm roots. Preserve source path hashes and source records. Refuse ambiguous first transition from remembered source configuration without explicit home selection.
- Workspace/database/state cannot be stored inside the package root. Root relocation requires explicit validation/registration; never silently migrate/merge source state.
- Python resource override is `MLSTUDIO_RESOURCE_ROOT` (directory containing `alembic.ini` and `alembic/`). Wheel includes equivalent resources. One resolver selects explicit root, bundled wheel assets, or validated development checkout; never accepts the old venv-parent coincidence.

## Review focus

- Conflicting selection, unknown schemas/fields, path traversal, symlink/junction escape.
- Wrong Node/Python/backend/frontend version or incompatible compiled API endpoint.
- Source configuration/home ambiguity and repeated/relocated packaged registration.
- Missing/incorrect migrations, external configured DB safety, no venv-parent staging.
- Occupied ports, partial startup, real abort/Ctrl+C and owned descendant cleanup.

## Tasks

- [x] Backend: central migration resources, wheel inclusion, bridge reuse, focused failure/upgrade tests.
- [x] Manifest: strict Rust types, portable contained paths, resource/endpoint checks and unit tests.
- [x] CLI: explicit mode, stable state, prepared registration/verify/doctor, mode-aware shared server commands/health/ports and tests.
- [x] Integration: source smoke and outside-checkout packaged CLI smoke, real Project/Run/inference, assets, abort, restart, relocation, Ctrl+C.
- [x] Documentation: contract/reference, ADR evidence (remain Proposed), development reproduction and limitations.
- [x] Validation: Cargo fmt/test/Clippy, focused backend/regression checks, source/package smoke, whitespace, final review. Broaden tests where shared lifecycle/resource behavior warrants.

## Ownership

Backend resource worker owns backend Python and bridge edits. Manifest worker owns `cli/src/packaged.rs`. Coordinator owns other Rust files, integration harness and documentation. No shared-file concurrent edits.

## Verification evidence

- Rust: 14 tests pass; fmt and Clippy clean. The Windows symlink test explicitly
  reports/returns when the host lacks symlink privilege (1314); that branch is not
  evidence of a real symlink escape exercise on this host.
- Backend: 114 resource/migration/Project/Dataset tests and 76 related Run/boundary/
  tracking/regression tests pass. Ruff check/format pass for modified Python.
- Built wheel inspected: real Alembic ini/env/revisions included, no pyc/cache files.
  Installed wheel required_heads() resolves bundled assets outside the checkout.
- Existing source smoke passed in cli/target/commit02-source-smoke, with disposable
  workspace/state: actual install/build/migrate, doctor, both servers, logs/status, abort.
- Packaged smoke passed outside the checkout with the compatibility migration tree
  removed: 12 frontend asset checks, real successful Run/MLflow, frozen-source fresh
  inference, repeat registration bytes unchanged, missing known DB rejected, restart,
  foreground signal, asset relocation with env fixed, owned cleanup.
- No full backend suite or macOS/Linux runtime acceptance; no browser visual review
  needed for this runtime-only change. Source npm ci reported seven moderate audit
  findings; dependency versions were not changed by this milestone.
- Review found dependency closure and known-database replacement gaps; both fixed,
  with focused tests/integration assertions. ADR remains Proposed.
