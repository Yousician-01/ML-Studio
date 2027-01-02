# Final distribution test audit

Starting source: e144308863f9ac3b3559a8a2d7cd220309403596.
Branch: chore/test-suite-cleanup. npm publication and public runtime asset creation
are paused. Existing distribution worktrees, the preservation stash and generated
artifacts are retained. AWS and the deployed playground are unchanged.

## Confirmed failures and fixes

Evidence: GitHub run 53196374168. Linux job 164733238577 failed Clippy because
Package.node_signals was stored but only read in cfg(windows) launch code.
The field and struct initializer are now Windows-only. Manifest path resolution,
file presence and recursive containment validation remain unconditional; the
adapter still ships on every platform. A new all-host test rejects its absence.
No lint level or allow(dead_code) suppression is introduced.

macOS ARM64 job 164733238805 and Intel job 164733238874 failed the same full argv
assertion: actual trust file /private/var/folders/... versus expected /var/folders/...
The launcher correctly resolves trusted files. The expected trust path now uses
realpathSync; the assertion still checks the complete argv, including unmodified
user arguments. Real package-root aliases and outward symlink escapes are tested
using native Unix symlinks or Windows directory junctions, without blanket skips.

A further build-smoke defect was reproduced with the exact hash-pinned Linux
CPython archive: 125033185 bytes, 25 case-alias groups, including terminfo/2/2621A
and terminfo/2/2621a. The Python smoke extractor rejected it as Duplicate interpreter
member before extraction, although the Rust extractor already permits Linux case
distinctions. The Python smoke now matches that host policy. Exact duplicates
remain rejected everywhere, case aliases remain rejected on Windows/macOS, and
containment/device/special-member/data-filter checks are unchanged. Two tests cover
these host-specific acceptance/rejection paths. Native Linux extraction/runtime
acceptance remains required; Windows mock-policy checks do not certify it.

Native PR run 53199532689 then exposed four macOS extraction failures: the
fixture returned an uncanonicalized /var temporary root, while extraction rejects
symlinked ancestors. The fixture now canonicalizes its newly created owned root,
matching production resolved_location behavior. Extraction protections and the
explicit symlink-parent rejection regression remain unchanged. The subsequent
macOS artifact-contract step exposed the same lexical /var assumption in the
Python archive fixture; its owned temporary root is now resolved as well. No
production extractor is relaxed.

The final native matrix passed on commit 24b591d, but Contributor CI run
53201086004 failed one of 790 backend tests: scoreless Code reporting exceeded
the unchanged 20-second test wait. Local reproduction before correction passed
in 3.53 seconds, so the CI timing cannot be reproduced or attributed conclusively
to a deadlock. Static inspection established an unnecessary unconditional
sklearn.metrics import on the scoreless binary-report path. Import roc_auc_score
only when valid scores and both classes require it; metric/report semantics stay
unchanged. A focused regression rejects sklearn imports on that scoreless path.
Existing real execution/reporting tests and their deadlines remain intact.
Native Contributor CI must confirm the correction; no retry-only fix is claimed.

## Inventory and entry points

Counts below are static test definitions (AST for Python, top-level test() for
Node, #[test] for Rust), not pytest parameter-expanded cases. Helper-only modules
are not counted as test modules. Source/generated fixtures are retained.

| Suite | Test modules | Definitions before -> after | Entry/CI |
| --- | ---: | ---: | --- |
| Backend |40|339 ->340|backend: python -m pytest; Contributor CI. Collection:790 ->791 cases |
| Frontend |21|100 ->100|frontend: npm test; typecheck/lint/build; Contributor CI |
| npm launcher |1|12 ->14|node --test packages/cli/tests/*.test.cjs; native CLI workflow |
| Distribution |6|47 ->49|python -m unittest discover -s scripts/distribution/tests -p 'test_*.py'; CLI workflow |
| Rust |6|55 ->56|cargo fmt/test/clippy; native CLI workflow; cfg changes affect native collection |
| Controller |13|91 ->91|PYTHONPATH=backend/src python -m pytest deploy/controller/tests; deployment gate, not npm CI |
| AWS |5|44 ->44|PYTHONPATH=backend/src python -m pytest deploy/aws/tests; deployment gate, not npm CI |
| Container |1|9 ->9|python -m unittest discover -s deploy/container/tests -p 'test_*.py'; host-side checks |

No tests are deleted. Six regressions are added. One optional diagnostic is
renamed/classified explicitly; it is not removed or substituted for release gates.
Windows Rust collection before: 50 pass,1 ignored (51 cases). After: 50 pass,
2 explicitly ignored diagnostics (52 cases), plus the selected diagnostic is run
separately with a real retained candidate. Native results must be recorded per OS.

## Removal/consolidation candidates reviewed

An exact Python test-body fingerprint scan found two apparent duplicate pairs:

- test_source.test_explicit_inference_rules and
  test_semantics_visual_eda.test_semantic_v2_regressions share a one-line assertion,
  but exercise 15 versus 25 distinct input matrices (datetime/numeric/missing cases
  versus expanded identifier/UUID/name heuristics). These are not duplicate tests.
- test_public_policy.test_unlisted_and_ambiguous_reads_denied and
  test_frontend_whitelist_does_not_allow_arbitrary_paths share rejected(GET,path),
  but cover 14 API/encoded traversal cases versus 6 static/frontend routing cases.
  Both security boundaries remain covered separately.

No duplicate behavior with identical inputs, fixture context and supported caller
was established. No fixture consolidation would remove meaningful repetition
without broadening this PR. Therefore no deletion or consolidation is justified.

experiments/npm-distribution/probe.py, pack.mjs and mls.cjs remain documented
ADR0002 feasibility reproductions, not mandatory production tests. Their documented
caller still exists; they are not deleted merely because production uses a newer
launcher. backend/tests/released_v01.py and regression_fixtures.py preserve real
compatibility fixtures and are not obsolete historical decoration.

## Mandatory acceptance versus diagnostics

All shipped targets still require source CLI lifecycle, source-free packaged
installation, managed acquisition/recovery and npm tarball/runtime acceptance.
They exercise distinct boundaries and are intentionally not merged:

- cli/smoke.py: source install, two real servers, readiness/status/logs and ownership.
- scripts/distribution/smoke.py: non-editable wheel/resources, offline install,
  standalone assets, actual training/MLflow/inference, persistence and interruption.
- cli/managed_smoke.py: trusted manifests/artifacts, cache integrity, live locks,
  interrupted provisioning, failed promotion and retained historical runtime/data.
- cli/npm_smoke.py: packed contents, Node handoff, literal arguments, first start,
  cold/cached runtime, console interruption, npm removal and persistent data.
- prepare_release.py: exact clean source, matching manifest digests, fresh native
  evidence and manual CI provenance. Dirty/resumed development inputs stay barred.

Two Rust external-artifact diagnostics are explicitly opt-in: existing
extract::tests::real_windows_candidate_archives and renamed
release::tests::actual_local_development_candidate. The latter previously returned
success without assertions if a hard-coded old local candidate was missing or
foreign. It now requires explicit MLS_ARCHIVE_CANDIDATE_DIR and fails on absent
or wrong-host inputs when requested. Synthetic parser/integrity unit tests and
all real native release acceptance remain mandatory and unchanged.

Example targeted diagnostic (development inputs only):

```text
MLS_ARCHIVE_CANDIDATE_DIR=<native-dirty-candidate> cargo test --manifest-path cli/Cargo.toml --locked release::tests::actual_local_development_candidate -- --ignored --exact
```

Controller private/public Docker smokes and firewall/resource/session-isolation
acceptance remain mandatory for playground changes. They require an appropriate
Docker/Linux host; they are not silently represented by host-side unit tests or
npm acceptance. AWS tests are mocked and do not establish live infrastructure
acceptance. No deployment behavior or test is removed in this PR.

## Release boundary

Only Windows x64 is currently release-enabled. Linux/macOS require their real
native packaged/runtime/npm acceptance before support can be claimed; passing the
repaired unit tests alone is insufficient. CI discovery, lint strictness and
public/local separation remain intact. Candidates from earlier source revisions
are superseded by the final merged cleanup commit, even if their Windows job passed.
No npm package or public GitHub runtime asset is published by this cleanup task.
