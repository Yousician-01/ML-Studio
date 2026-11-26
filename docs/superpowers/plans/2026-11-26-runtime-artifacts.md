# Reproducible Runtime Artifacts Implementation Plan

> Use subagent-driven-development. No commits, publication, branch changes or user-data access.

**Goal:** Versioned verified native artifacts usable by Commit 02 without source builds or floating dependency resolution on the end user's machine.
**Architecture:** Keep schema-1 runtime manifest unchanged. Add a release-artifact manifest binding component archives, wheel locks and pinned managed CPython metadata. Python standard-library build tooling separates archive verification, dependency locking, assembly and disposable native acceptance. FastAPI/Next remain independent Rust-owned servers.
**Spec:** User Commit 03 attachment; Proposed ADR 0002 and actual Commit 02 code.
**Tech Stack:** Existing Cargo/Hatchling/Next, pinned build-only dependency resolver, Python archive/hash utilities.

## Constraints / rulings
- Requested feature branch is clean; work in place without Git mutations.
- CPython 3.14.2 standard GIL / cp314, Node 24.13.0 initially; independently versioned backend/frontend/CLI stay unchanged.
- Packaged frontend fixed API http://127.0.0.1:18000/api/v1, frontend 13000; source behavior unchanged.
- Build outputs under ignored cli/target/distribution; no copied developer venv.
- Managed interpreter archives have exact upstream URLs/hashes/sizes; no runtime downloader or auto-update.
- Linux GNU x64 baseline Ubuntu 24.04; macOS native CI gates, not certification inferred from labels.
- Checksums detect byte mismatch, not publisher authenticity. No signature/provenance claims.

## Tasks
- [x] Locks/runtime metadata: inspect constraints, resolve four marker-correct binary-only graphs, record exact wheel hashes and managed CPython metadata, reproducible lock verification.
- [x] Archive contract: safe deterministic assembly, strict release manifest, digest/size/member validation, traversal/link/sensitive-file tests and license inventory.
- [x] Native builder: pinned build inputs, Rust release/backend wheel/Next standalone, stage coherent runtime and archives, offline fresh-env installation and real packaged smoke.
- [x] CI: extend current native matrix, assert machine architecture, verify/smoke per target, manual-only candidate upload.
- [x] Audit/docs: investigate npm findings and traced production exposure, document build/schema/platform/license limits and ADR evidence.
- [x] Review/validation: focused tests, Rust gates, backend resources, frontend build, offline install, native synthetic Run/inference, repeat assembly check, whitespace and final review.

## Review focus
- Archive collisions/traversal, links and platform path aliases must fail before extraction.
- Wrong marker branches and missing native wheels must block the target, never yield incomplete green output.
- Manifest hashes must bind exact published candidate bytes and a coherent fixed API build.
- Native smoke must start from final-path environments outside checkout; source .env/workspace must not leak.
- Unavailable native platforms and unresolved license/security questions must remain explicit.

## Delegation/interfaces
- Locks worker owns distribution/targets.json, distribution/locks/, scripts/distribution/locking.py and focused lock tests. Publish interfaces before assembly integration.
- Archive worker owns scripts/distribution/artifacts.py and focused archive tests: sha256(path), create_archive(root, output), verify_archive(path), extract_archive(path, destination), artifact_record(path, kind), verify_release(path), inventory(root).
- Coordinator owns build orchestrator, frontend opt-in standalone configuration, CI, integration and documentation.
- Security worker performs read-only dependency audit and managed-runtime/Node licensing review; reports evidence, no shared file edits.

## Final evidence and limits

See docs/development/v0.6-artifact-evidence.md. All four dependency graphs and wheel
bytes verified; Windows native managed acceptance passed. Remote macOS/Linux native
CI remains unexecuted. No release/publish/Git mutation. Review findings for browser
license closure, CI path coverage and inner dependency wheel safety were fixed.
