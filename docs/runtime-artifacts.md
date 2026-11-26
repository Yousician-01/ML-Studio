# Runtime artifacts (v0.6 Commit 03)

These are native build candidates, not a published npm installer. The Rust CLI,
FastAPI backend and Node Next.js server keep their existing independent roles.
Read [the prepared runtime contract](distribution-runtime.md) first. ADR0002 remains
Proposed; this milestone adds build-time verification, not publisher authentication.

## Two contracts

`manifest.json` inside the application ZIP is the unchanged strict Commit02 runtime
schema1. `release.json` is a separate strict artifact schema1. Its immutable identity
is application version + native target + source identity + artifact SHA256s. Backend,
frontend and CLI retain independent versions (0.2.0,0.2.0,0.5.0 currently).

Release fields: `schema_version`, `application_version`, `target`, `source_revision`,
`source_dirty`, `source_sha256`, `components:{cli,backend,frontend}`,
`python:{version,abi,distribution}`, `node:{version_range,tested}`,
`rust:{compiler,target}`, `runtime_manifest`, `artifacts`, `locks:{filename,sha256}`,
`compatibility:{os,arch,baseline}`. Each artifact record has exactly
`kind,filename,content_type,bytes,sha256`. The seven kinds are `cli`, `application`,
`wheelhouse`, `backend-wheel`, `python`, `lock` and `licenses`. Filenames are local
portable names, never paths or URLs. `python.distribution` binds the exact versioned
upstream archive URL/name/size/hash and licensing/compatibility metadata from
`distribution/targets.json`. Artifact records and embedded resources must agree.

```text
cli/target/distribution/<candidate>/
  release.json
  mlstudio-0.6.0-<target>-cli.zip
  mlstudio-0.6.0-<target>-application.zip
  mlstudio-0.6.0-<target>-wheelhouse.zip
  mlstudio-0.2.0-py3-none-any.whl
  cpython-3.14.2+20251217-<upstream-target>-install_only.tar.gz
  <target>.json                    # approved dependency lock
  THIRD_PARTY.json
  acceptance.json                  # written only after native smoke succeeds
  work/                            # build inputs/caches; NEVER a release payload
```

CLI ZIP: executable, project license and target Rust notices. Application ZIP:
`manifest.json`, backend wheel/real migrations, bridge/helpers, standalone frontend,
static/public/Monaco assets and notices. Wheelhouse ZIP: `wheels/*.whl`, approved
`lock.json` and hash-locked `requirements.txt`. A fresh environment is created at
its final path and installed offline; no developer venv is copied/distributed.

Each assembled ZIP has a sorted `ARCHIVE-MANIFEST.json` of exact regular-file sizes
and hashes. Fixed ZIP times/modes make repeated assembly of the same payload byte
identical. Verification rejects traversal/absolute/device paths, ambiguous case or
duplicate members, prefix conflicts, links/reparse points, special files, secrets
and development caches. Wheel RECORDs are checked separately. Extraction requires
a new destination. Managed CPython is separately hash/size checked; tar acceptance
allows only internal interpreter links and Python's data extraction filter.

## Pinned inputs and target policy

CPython3.14.2, GIL-enabled/cp314, preserves the existing compatibility baseline.
The exact Astral python-build-standalone20251217 archives are pinned; this is not
an endorsement of the newest security patch. Review interpreter security updates
before public provisioning. Never substitute another patch or free-threaded build
without new artifacts and native compatibility evidence.

Runtime dependency locks under `distribution/locks/<target>.json` record the full
marker-correct graph, one exact compatible wheel per package, PyPI URL, SHA256 and
length. Matching requirements pin every version and hash. Build tools have separate
`<target>-build` locks. Locks derive from project constraints via pinned uv0.13.10,
not developer `pip freeze`. Normal builds consume approved locks, never resolve
ranges. Constraint/target/resolver drift fails validation. Updating a lock is a
reviewed build-maintenance action; sdists are forbidden. Resolver refresh uses a
fixed cutoff recorded in the lock; retained lock bytes remain authoritative.

Node is supplied externally, not redistributed. Build/acceptance use24.13.0; the
release policy is `>=24.13.0 <25`. Only the recorded tested version has acceptance
evidence. Commit02's runtime schema checks Node major, not this full release range;
the future installer must enforce the release constraint. Rust1.99.1 builds with
Cargo.lock and path remapping. Cross-compilation is not native acceptance.

The packaged frontend is built explicitly with `MLSTUDIO_STANDALONE_BUILD=1` and
`NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:18000/api/v1`; frontend port13000. The
builder checks the emitted URL. Source CLI/development builds remain unchanged.
Changing environment variables at launch cannot retarget a client bundle.

| Target | Build baseline | Current acceptance |
| --- | --- | --- |
| windows-x64 | Windows11 x64, CPython3.14.2, Node24.13 | See local evidence below/acceptance report |
| linux-x64 | Ubuntu24.04 GNU x86_64; scientific wheels need manylinux2.28 | Native CI required; full ELF/glibc floor not certified |
| macos-arm64 | macOS15 ARM64; scientific wheels require macOS12+ | Native CI required; older OS unverified |
| macos-x64 | macOS15 Intel; scientific wheels require macOS10.15+ | Native CI required; older OS unverified |

The managed interpreter and Rust/native Node dependencies may impose higher floors
than Python wheel tags. No musl, Linux ARM64 or Windows ARM64 artifact is implied.

## Build and verify

Use the exact Python/Node/Rust versions above. From the repository root:

```powershell
# Network: exact upstream managed interpreter bytes, verified against targets.json.
backend/.venv/Scripts/python.exe scripts/distribution/smoke.py fetch-python --target windows-x64 --output cli/target/distribution/python-windows-x64.tar.gz
# Network only for absent approved wheels, npm ci and Cargo locked dependencies.
backend/.venv/Scripts/python.exe scripts/distribution/build.py build --target windows-x64 --output cli/target/distribution/candidate --python-archive cli/target/distribution/python-windows-x64.tar.gz
backend/.venv/Scripts/python.exe scripts/distribution/build.py verify cli/target/distribution/candidate/release.json
# Offline wheel install; real Rust-owned servers, synthetic Run/MLflow/inference.
backend/.venv/Scripts/python.exe scripts/distribution/smoke.py run cli/target/distribution/candidate/release.json
```

Use a new output directory each time. A dirty tree is rejected by default. During
uncommitted development only, `--allow-dirty` creates an explicitly marked candidate;
it must not be presented as a clean release build. Source hashing includes tracked
and unignored new files, excluding Next's generated next-env.d.ts. Nothing commits,
pushes or publishes. No user workspace or remembered CLI configuration is used by
smoke; temporary evidence is retained on failure and removed on success (`--keep`
retains it). State/workspace stay outside application payloads. The smoke records
its exact release digest, native target, interpreter, offline install, HTTP/assets,
real training/MLflow/fresh inference, persistence, foreground shutdown and cleanup.

For lock refresh only, bootstrap uv0.13.10 in a disposable build-tool location, then:

```powershell
backend/.venv/Scripts/python.exe scripts/distribution/locking.py resolve --target windows-x64 --uv <pinned-uv-executable>
backend/.venv/Scripts/python.exe scripts/distribution/locking.py resolve --target windows-x64 --build-tools --uv <pinned-uv-executable>
backend/.venv/Scripts/python.exe scripts/distribution/locking.py download --target windows-x64
backend/.venv/Scripts/python.exe scripts/distribution/locking.py verify --target windows-x64
backend/.venv/Scripts/python.exe -m unittest discover -s scripts/distribution/tests -p "test_*.py"
```

Repeat target selection for the other three targets; never use host `pip freeze`.
The existing CLI workflow now builds/verifies/smokes on each native matrix target,
asserting actual host architecture. Missing locks/wheels or runtime failures fail
the job. Only manual workflow_dispatch runs retain candidate artifacts; PR jobs have
read-only permissions, no publishing credentials and no artifact upload.

## Reproducibility and review gates

Pinned wheel versions/hashes establish deterministic dependency consumption. The
archive tests demonstrate identical assembly bytes for identical inputs. Independent
full Next/Rust/backend builds are not claimed byte-identical: Next BUILD_ID and
platform-native toolchains can differ. Compare source identity, locks, inventory
and structure, not just independent build hashes. Current output includes dirty-tree
local evidence only until a clean CI build is run.

[Security and licensing](development/v0.6-artifact-security.md) records the npm audit
and manual compliance review items. Complete native acceptance on all four targets,
review copyleft/native notices and source obligations, approve a trusted artifact
host/manifest delivery path, and decide provisioning/extraction/cache rules before
Commit04. Checksums and consistency do not authenticate a publisher. No production
downloader, npm publication, release creation, auto-update or rollback exists here.

## Local evidence

[Exact candidate hashes and commands](development/v0.6-artifact-evidence.md) record
Windows managed-runtime acceptance. Other native targets await CI; wheel availability
and integrity alone do not establish execution support.
