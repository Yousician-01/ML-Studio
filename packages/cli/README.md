# ML Studio npm launcher (unpublished)

`@ml-studio/cli` is the confirmed package name in the maintainer-owned npm
organization. Publication has not occurred. This package remains private and its
publishing hook deliberately fails until production verification and approval.
The checked-in catalog is unconfigured: help/version work, but runtime commands
fail clearly until reviewed native artifacts and trusted descriptors are assembled.

Node **24.13.0**, including npm, is the currently verified prerequisite. The initial release candidate is **Windows x64** (Windows 11 locally verified).
Clean native CI and production-download acceptance are still required before
release. Linux/macOS are validation targets only, not advertised release platforms.
ARM Linux, 32-bit targets, Alpine/musl and other Node versions are unsupported.

Proposed commands after a real approved package is available (not published now):

```sh
npm install -g @ml-studio/cli
mls --help
mls --version
mls install                 # optional preparation without starting
mls start                   # first start provisions; later starts verify/reuse
mls status
mls logs --follow
mls doctor
mls abort                   # stop both owned servers, retain all data
mls start --offline         # requires a complete previously verified installation
```

`mls --version` reports the npm/application version; the Rust component retains
its own version in the release metadata. `mls --help` is local and never downloads.
There is no `mls stop` command. Foreground Ctrl+C stops both servers; closing a
logs follower does not stop them. Unix signals are forwarded to Rust. Windows
console Ctrl+C/CTRL_BREAK reaches Rust directly; the wrapper waits for cleanup
and never implements Ctrl+C using TerminateProcess. An active-start SIGTERM
handler requests Rust's existing owned `abort` instead of killing server PIDs.

npm installation has no install/postinstall downloads, frontend builds or Python
setup. The explicit install/start command delegates verified provisioning to Rust.
It uses the Node executable running this launcher, not another `node` on PATH.
The existing Python FastAPI and Node Next.js servers remain separate processes.
Git, Rust, Docker and system Python are not end-user prerequisites.

Runtimes, locks, logs and caches live in the existing user-local ML Studio CLI
storage; projects live in the existing ML Studio workspace. `--home <path>` and
`MLS_STATE_HOME` remain available for explicit external locations. Package/npx
cache directories cannot be used for those persistent locations. npm uninstall
removes the launcher, not projects or installed runtimes. Reinstall the same
approved launcher to reuse them. There is no automatic runtime garbage collection.

The npm entry always pins its application version, Node and trust descriptor.
Use the standalone Rust CLI for advanced `--repo`, `--runtime-root`, alternate
Python or independently supplied managed descriptors. Those interfaces are not
changed by the npm launcher.

See [the repository npm distribution guide](https://github.com/Yousician-01/ML-Studio/blob/feature/v0.6.0-npm-distribution/docs/npm-launcher.md)
for build-only fixture commands, trust boundaries and remaining release decisions.

## Download and data requirements

First `mls install`/`mls start` needs HTTPS access to the approved versioned GitHub
Release and its GitHub asset CDN redirects. It downloads the pinned Python,
application and locked wheelhouse; no system Python installation is needed.
Current Windows development measurements are about 146 MiB compressed and 0.9 GB
installed runtime plus cache; reserve at least 2 GB for initial preparation. Final
clean release sizes may differ. Old releases/failure evidence are retained, so
later versions can require additional space. A completed installation can restart
with `--offline`; an incomplete cache cannot bootstrap offline.

Default persistent locations (npm removal does not delete them):

| Data | Windows default |
| --- | --- |
| Runtime/cache/logs | `%LOCALAPPDATA%\ML Studio CLI` |
| Projects/datasets/runs/MLflow | `%LOCALAPPDATA%\ML Studio` |

Explicit `MLS_STATE_HOME` and `--home`/`MLSTUDIO_HOME` overrides remain available.
Keep them outside npm/npx directories. Windows runtime-state paths cannot contain
semicolons due to a pinned Python DLL-loading limitation; spaces are supported.
Manual Code execution keeps the existing explicit opt-in and local trust model.

See the repository [release checklist](https://github.com/Yousician-01/ML-Studio/blob/feature/v0.6.0-npm-distribution/docs/npm-release.md)
for clean builds, approved descriptor generation and publication prerequisites.
