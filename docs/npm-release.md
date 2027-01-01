# npm release preparation (not publication)

The confirmed name is **@ml-studio/cli**, executable **mls**, proposed version 0.6.0.
Read-only registry checks on 2027-01-02 confirmed the authenticated account is an
owner of ml-studio. No username, token or credential was printed. The package
lookup returned E404. Organization-level publish authority is confirmed; active
credential write restrictions, interactive 2FA and publisher policy still need
pre-publication confirmation. Do not inspect or commit tokens/.npmrc files.

`publishConfig` selects public access and registry.npmjs.org. Both `private:true`
and an unconditional failing prepublishOnly remain. No npm publish/stage command
has been attempted. Source catalogs remain unconfigured until clean inputs exist.

## Existing hosting and native evidence

Existing GitHub releases v0.5.0, v0.4.0-beta.1 and v0.2.0 have no assets. Recent
successful remote CLI runs are for older v0.5 source, not this distribution code.
The existing workflow has four native runners; its coverage declaration alone is
not acceptance. This task adds npm pack/install acceptance to that workflow, but
has not dispatched it. The current Windows development acceptance was real; it
was dirty and resumed after a harness-only fix, so it is NOT production evidence.

`distribution/release-policy.json` initially enables only windows-x64 as a release
candidate. Windows 11 x64 is locally verified. The final approved commit must pass
fresh clean Windows native CI before any release. Linux/macOS remain experimental
CI targets until their own complete packaged/runtime/npm checks pass and a reviewed
policy update enables them. Never infer Unix executable-mode results from Windows.

## Fixed GitHub Releases layout

Repository: **Yousician-01/ML-Studio**. Use one versioned tag per native target:

```
runtime-v0.6.0-windows-x64
https://github.com/Yousician-01/ML-Studio/releases/download/runtime-v0.6.0-windows-x64/release.json
https://github.com/Yousician-01/ML-Studio/releases/download/runtime-v0.6.0-windows-x64/<exact-artifact-filename>
```

Platform tags avoid flat-asset-name collisions for release.json, THIRD_PARTY.json
and backend wheels across platforms. Existing verified filenames and bytes stay
unchanged. No latest/download URLs or mutable branch URLs are used. Never clobber
assets or move a released tag; use a new version after a correction. Enable GitHub
release immutability if available. The runtime still verifies all lengths/hashes;
a replaced asset fails verification rather than being silently accepted.

Approved download hosts are github.com, release-assets.githubusercontent.com and
objects.githubusercontent.com, accounting for GitHub asset redirects. Actual
anonymous HTTPS redirect/download acceptance must pass after upload. Do not add
arbitrary hosts or accept hashes supplied only by an untrusted download response.

## Required clean evidence

Each candidate directory must contain its exact original release.json and all
seven artifact kinds, plus:

- acceptance.json: source-free installation, real training/inference and shutdown.
- managed-acceptance.json: verified acquisition, persistence and recovery.
- npm-acceptance.json: fresh non-resumed tarball/start/training/interruption,
  uninstall persistence and offline reinstallation; Unix mode checks if applicable.
- ci-provenance.json: manual cli.yml run, repository, target, approved source SHA,
  source digest, manifest digest and workflow/run identity.

The workflow writes provenance only after those native checks pass. PR checks
remain useful, but a temporary PR merge commit is not a final release build.
The offline gate checks exact source/release identities and all required results.
CI receipts are build evidence, not cryptographic attestations: the maintainer
must verify the real GitHub run/job, SHA and successful checks before approving
inputs. Never trust a report merely downloaded alongside arbitrary artifacts.

Current development candidates are rejected. There are intentionally no invented
production hashes or runnable placeholder trust descriptors in source control.

## Exact release order (future approved operations only)

1. **Source review/commit.** Review and commit all intended compatibility, dependency,
   launcher and release-preparation changes. Keep the original work. Record the
   approved 40-character source commit. No commit is made by this task.
2. **PR/CI.** Push/open the PR only when authorized; pass required contributor checks
   and native candidate checks. If source changes or the final integration commit
   differs, do not reuse the earlier candidate.
3. **Final clean artifact generation.** On that exact approved branch/tag ref run:

   ```text
   gh workflow run cli.yml --repo Yousician-01/ML-Studio --ref <approved-ref>
   ```

   Confirm the run SHA equals the approved commit, source_dirty=false and all
   required native checks pass. This uses pinned tools/locks; never --allow-dirty.
   CI creates byte-exact runtime archives, source/digest metadata and three native
   acceptance reports. Manual-run artifacts expire after seven days; download and
   preserve them promptly. Do not substitute old local archives.

   ```text
   gh run download <run-id> --repo Yousician-01/ML-Studio --name mlstudio-runtime-windows-x64 --dir <clean-input/windows-x64>
   python scripts/distribution/build.py verify <clean-input/windows-x64/release.json>
   python scripts/distribution/prepare_release.py prepare --source-revision <approved-40-character-sha> --output <new-offline-plan> --candidate windows-x64 <clean-input/windows-x64>
   ```

   The last command is offline. It preserves every artifact byte, creates exact
   digest/size-bound trust/windows-x64.json, and records the fixed GitHub tag/asset
   list in production-plan.json. It does not create tags/releases or contact AWS.
   Keep these locally derived, reviewed descriptors independent of runtime downloads.
   Keep downloaded inputs/plans/staging outside the checkout, or under ignored
   cli/target, so release preparation does not dirty the approved source tree.
4. **GitHub asset upload, only after approval.** Create a draft target release pointing
   to the same approved commit. Upload exactly the assets listed in production-plan
   (seven artifact kinds, original release.json and acceptance/provenance reports),
   never work/, secrets, caches, databases or a development npm fixture. Review
   uploaded digests against the offline plan; do not use --clobber. Publish the
   artifact release only after it is complete so anonymous download URLs work.
5. **Private production package assembly and HTTPS acceptance.** From a clean checkout
   at the same approved commit:

   ```text
   python scripts/distribution/npm_package.py --output <new-private-production-package> --candidate windows-x64 <offline-plan/windows-x64> <offline-plan/trust/windows-x64.json>
   python cli/npm_smoke.py --artifacts <offline-plan/windows-x64> --production-trust <offline-plan/trust/windows-x64.json> --report <outside-output/https-npm-acceptance.json>
   ```

   Assembly verifies source cleanliness, native evidence and the exact GitHub
   descriptor. It remains private/publication-blocked. The second command runs
   from disposable storage, uses real HTTPS production-mode acquisition with no
   --development, and verifies first start/training/cache/shutdown/removal. This
   has NOT been executed yet: the required clean uploaded assets do not exist.
6. **npm publication, separately approved.** Reconfirm npm account write/2FA policy
   without printing tokens. Review the complete production catalog, native binaries,
   notices and HTTPS acceptance. Only then remove private and the blocking hook
   in the approved staging copy, record that release authorization, npm pack,
   inspect/install the final tarball and verify that only intended metadata differs.
   Leave source safety defaults in place until a reviewed policy change. The final
   authorized operation is npm publish <reviewed-tarball> --access public, with the
   chosen dist-tag/2FA policy. Nothing in this task runs it. Do not publish a dirty
   or development fixture, or an unconfigured package.

## Actual installation requirements and storage

Node **24.13.0 including npm** is currently the only verified Node version. First
install/start requires Internet HTTPS to the approved GitHub release/CDNs. It
fetches pinned Python, locked wheels and the prebuilt application; Git, Rust,
Docker and system Python are not user prerequisites. npm installation itself
performs no application downloads. After complete preparation, --offline reuses
verified state; there is no floating latest-release discovery or auto-upgrade.

Current Windows development measurements: about 146 MiB compressed downloads and
0.9GB installed runtime/cache. Allow at least 2 GB initially per version; clean
release sizes must be recalculated, and old/failed attempts are retained.

| Persistent data | Windows default |
| --- | --- |
| Runtimes/downloads/state/logs | %LOCALAPPDATA%\ML Studio CLI |
| Projects/datasets/runs/MLflow | %LOCALAPPDATA%\ML Studio |

MLS_STATE_HOME and --home/MLSTUDIO_HOME can select explicit external paths. npm
uninstall does not delete these. Do not put them in npm/npx caches. Spaces work;
semicolon-containing Windows runtime-state paths fail pinned Python DLL loading
and are rejected with guidance. Local code execution retains its existing opt-in;
no hosted visitor limits, abandonment expiration or EC2 shutdown are enabled.

After a real approved publication, proposed commands are npm install -g
@ml-studio/cli, then mls start; mls install is optional. mls status, mls logs
--follow, mls doctor and mls abort retain their existing documented roles.

The full developer dependency audit still has nine findings (including one
critical). Release builds execute that tooling on trusted inputs. Keep its
triage separate; no force upgrades or audit suppression are included here.
