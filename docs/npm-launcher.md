# npm launcher: implementation and release boundary

The private `packages/cli` package uses the confirmed **@ml-studio/cli** name
in the maintainer-owned npm organization, not the `distribution-poc` experiment name. Nothing is
published. No production download URL is invented. No new application server,
provisioner, runtime schema or persistence store is introduced.

## Layout and trust

```
packages/cli/
  bin/mls.cjs                 # npm executable, no shell interpolation
  lib/launcher.cjs            # platform, bundled-file verification, process handoff
  package.json                # private; exact Node24.13.0; no dependencies/install hooks
  release.json                # deliberately unconfigured checked-in catalog
  tests/launcher.test.cjs
assembled package only:
  vendor/<target>/mls[.exe]    # verified native CLI + its complete license notices
  trust/<target>.json         # independently reviewed release digest/size/source
  release.json                # pins CLI and descriptor bytes, exact app version
```

`scripts/distribution/npm_package.py` consumes existing `build.py` candidates.
It verifies their archive contracts and binds target, Node versions, source
revision/digest and the supplied trust descriptor. The existing platform matrix
is authoritative. Multiple `--candidate` arguments assemble a multi-target package;
missing target artifacts cause an explicit error, never a fallback download.

Production assembly requires an operator-reviewed descriptor whose digest and
length match the exact local release manifest, approved HTTPS artifact locations,
and clean source. The descriptor must originate independently of the artifact
host. The installed, reviewed npm package is the trust delivery channel; a remote
manifest is never accepted merely because its server supplies matching hashes.
This is digest-pinning, not a new signature infrastructure. Protect publisher
credentials and local files; same-user filesystem compromise remains out of scope.

All catalogs and staged packages retain `private:true` and a failing
`prepublishOnly`. Removing these protections requires a separate approved release
change after scope ownership and release artifacts are confirmed.

## Explicit development acceptance (no publishing)

From the repository, using the already established native artifact builder:

```powershell
python scripts/distribution/build.py build --target windows-x64 --output cli/target/distribution/NEW-CANDIDATE --python-archive cli/target/distribution/python-windows-x64.tar.gz --allow-dirty
python scripts/distribution/npm_package.py --output cli/target/npm-fixture --development-fixture --candidate windows-x64 cli/target/distribution/NEW-CANDIDATE -
cd cli/target/npm-fixture
npm pack
# In a disposable directory OUTSIDE the checkout:
npm install --prefix <disposable-prefix> <absolute-tarball-path> --offline --no-audit --no-fund
```

The development switch explicitly generates a **local, development-only** digest
fixture. It cannot create a production descriptor. Invocation requires
`--development`, isolated `MLS_STATE_HOME`, and an explicit initial `--home` or
`MLSTUDIO_HOME`, enforced again by Rust. Production does not enable this implicitly.
Tests exercise npm pack/install, first start, real training, offline restart,
console interruption, owned shutdown and data retention after npm uninstall.
See `cli/npm_smoke.py` for the repeatable native acceptance command.

For production staging (NOT publishing), supply reviewed descriptors yourself:

```text
python scripts/distribution/npm_package.py --output <new-staging-directory> --candidate <target> <verified-artifact-directory> <independently-reviewed-trust.json>
```

Do not reuse old runtime archives after application/dependency edits. Every
candidate release records source_revision, source_dirty and source_sha256. An
uncommitted candidate is explicitly dirty and cannot be production-selected.
The npm catalog records these same provenance fields for every target.

## Commands and persistent storage

See `packages/cli/README.md` for exact user commands. `start` already performs
provisioning through managed Rust mode; the launcher does not run a separate
installer first. Status/logs/doctor/abort never provision. npm removal leaves the
existing state and user workspace alone. Paths with spaces and punctuation are
individual argv entries. No shell is used to launch Rust or the application.

Help/version need no platform artifact. Runtime commands fail closed when the
platform, exact Node version, bundled binary or trust descriptor is missing,
modified or mismatched. Arbitrary command arguments cannot override managed mode,
Node or trust pins. Existing standalone Rust source/prepared/manual-managed modes
remain supported; this npm interface intentionally selects packaged managed mode.

## Product parity and local behavior

The fetched origin/main and origin/feature/public-playground trees were identical
at integration (861f6db and 9c0070f). No product changes were missing. Product
frontend/backend, preprocessing, derived/datetime features, training, evaluation,
code execution and inference are shared. Distribution-only backend differences
are wheel migration resources, resource-aware configuration/revision checking,
package licensing, and corresponding tests; frontend security pins are newer.

Hosted controller adapters, visitor quotas, session abandonment and EC2 shutdown
remain deployment-only. Local capability404 stops presence probes; no recurring
heartbeat, public upload restrictions, visitor lifetime or AWS idle process is
started by npm/Rust. Local manual execution keeps its existing explicit
MLSTUDIO_CODE_EXECUTION_ENABLED opt-in (it is not made public-playground-denied).
Persistent projects retain their ordinary local behavior.

Repository references do **not** establish the running demo's deployed revision.
No live deployment receipt/image identity was inspected in this task.

Windows npm tarballs may record mode0644 even for bin entries because the host
filesystem has no POSIX execute bits. Windows acceptance verifies the LF shebang,
installed npm command shims and real execution. Native Unix staging chmods the
entry/binary to0755; native acceptance must verify those tar modes and execution.
Windows results do not certify Unix executable permissions.

The pinned Windows Python distribution failed DLL imports when its runtime path
contained a semicolon, including after relocation to a shorter semicolon path.
Identical interpreter bytes passed under a space-only path. The launcher rejects
semicolon-containing Windows state roots with guidance to set MLS_STATE_HOME to
an external semicolon-free path; this is an interpreter limitation, not shell
interpolation. Spaces remain supported.

## Remaining release requirements

- Ownership is confirmed. Complete publisher/2FA checks, version policy and trusted delivery.
- Supply reviewed production manifest digests, HTTPS artifact bases/host allowlists
  and clean native builds for each supported target. Confirm native executable
  signing/notarization and component/Python license/security review.
- Run native Linux/macOS acceptance; Windows does not certify those platforms.
- Keep exact Node24.13.0 until additional patches have real acceptance evidence.
- Frontend production audit is clear. The full developer graph still reports nine
  findings (seven moderate, one high, one critical), under ESLint/TypeScript tooling
  including cross-spawn, js-yaml and minimatch. These tools run on release build
  machines although the npm launcher has no dependencies and application runtime
  builds exclude their normal dev dependency graph. Next's vendored helpers are
  a separate surface; zero npm production findings is not a complete code audit.
  Treat build inputs as trusted and triage these advisories separately. No force
  upgrades or audit suppression are part of this launcher change.

See [npm release preparation](npm-release.md) for the initial Windows-only policy,
exact clean CI evidence gates and future GitHub/npm release order.
