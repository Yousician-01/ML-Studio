"use strict";
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const { spawn } = require("node:child_process");
const os = require("node:os");
const ROOT = path.resolve(__dirname, "..");
const PLATFORMS = Object.freeze({ "win32-x64": "windows-x64", "linux-x64": "linux-x64", "darwin-x64": "macos-x64", "darwin-arm64": "macos-arm64" });
const ACTIONS = new Set(["start", "install", "status", "logs", "doctor", "abort"]);
const HELP = `ML Studio npm launcher
Usage: mls <start|install|status|logs|doctor|abort> [options]
  start    Verify/provision the pinned release, then run both real servers
  install  Prepare the release and backed-up database migrations without starting
  status   Read owned session state; never provision
  logs     Show logs (--follow, --component backend|frontend); never provision
  doctor   Diagnose the installed release; never provision
  abort    Shut down the owned session; preserve projects, runtimes and logs
Options: --home <workspace>, --offline, --ca-cert <PEM>, --help, --version
Ctrl+C stops both servers. There is no stop or uninstall-data command.
Node 24.13.0 is the currently verified prerequisite. Git, Rust, Docker and system
Python are not required. npm install does not provision the application.
Runtime commands require bundled, reviewed release metadata for this platform.
Explicit development fixture packages also require --development and isolated
MLS_STATE_HOME plus --home (or MLSTUDIO_HOME) for first provisioning.
Advanced source/prepared modes remain available through the standalone Rust CLI.
`;
function target(platform, arch) {
  const value = PLATFORMS[`${platform}-${arch}`];
  if (!value) throw Error(`Unsupported platform ${platform}-${arch}. Supported targets: ${Object.keys(PLATFORMS).join(", ")}`);
  return value;
}
function within(root, value) {
  const relative = path.relative(root, value);
  return relative === "" || (!relative.startsWith(`..${path.sep}`) && relative !== ".." && !path.isAbsolute(relative));
}
function ownedFile(root, record, label) {
  if (!record || typeof record.path !== "string" || !record.path || path.isAbsolute(record.path)) throw Error(`Missing ${label} artifact. Install a package assembled for this target.`);
  const lexical = path.resolve(root, record.path);
  if (!within(root, lexical)) throw Error(`${label} path escapes the package`);
  let resolved;
  try { resolved = fs.realpathSync(lexical); } catch { throw Error(`Missing ${label} artifact: ${record.path}. Reinstall the reviewed package.`); }
  if (!within(fs.realpathSync(root), resolved) || !fs.statSync(resolved).isFile()) throw Error(`${label} artifact escapes the package or is not a file`);
  const bytes = fs.readFileSync(resolved);
  if (!Number.isSafeInteger(record.bytes) || record.bytes !== bytes.length || !/^[a-f0-9]{64}$/.test(record.sha256) || crypto.createHash("sha256").update(bytes).digest("hex") !== record.sha256) throw Error(`${label} integrity verification failed. Reinstall the reviewed package.`);
  return resolved;
}
function persistentPath(root, value) {
  if (!value) return;
  let resolved = path.resolve(value), ancestor = resolved;
  while (!fs.existsSync(ancestor)) ancestor = path.dirname(ancestor);
  resolved = path.join(fs.realpathSync(ancestor), path.relative(ancestor, resolved));
  if (within(fs.realpathSync(root), resolved) || resolved.split(path.sep).some(p => ["node_modules", "_npx"].includes(p.toLowerCase()))) throw Error("Persistent state/workspaces must be outside npm installation and npx cache directories");
}
function prepare(args, { root = ROOT, platform = process.platform, arch = process.arch, nodeVersion = process.versions.node, execPath = process.execPath, env = process.env } = {}) {
  const platformTarget = target(platform, arch);
  const catalog = JSON.parse(fs.readFileSync(path.join(root, "release.json"), "utf8"));
  if (catalog.schema_version !== 1 || !["production", "development", "unconfigured"].includes(catalog.mode)) throw Error("Unsupported bundled release catalog");
  if (!Array.isArray(catalog.node_tested) || !catalog.node_tested.includes(nodeVersion)) throw Error(`Unsupported Node ${nodeVersion}. This release is verified only with Node ${(catalog.node_tested || []).join(", ")}`);
  let actionIndex = -1;
  for (let i = 0; i < args.length; i++) {
    const flag = args[i].split("=", 1)[0];
    if (["--repo", "--runtime-root", "--python", "--node", "--managed", "--trust-file"].includes(flag)) throw Error(`${flag} cannot override the npm package's pinned runtime; use the standalone Rust CLI for advanced modes`);
    if (flag === "--home" || flag === "--ca-cert") {
      const value = args[i].includes("=") ? args[i].slice(args[i].indexOf("=") + 1) : args[++i];
      if (!value) throw Error(`${flag} requires a value`);
      if (flag === "--home") persistentPath(root, value);
    } else if (ACTIONS.has(args[i]) && actionIndex < 0) actionIndex = i;
  }
  if (platform === "win32" && (env.MLS_STATE_HOME || env.LOCALAPPDATA || "").includes(";")) throw Error("The pinned Windows Python runtime cannot load DLLs from a semicolon-containing state path. Set MLS_STATE_HOME to an external path without semicolons.");
  for (const value of [env.MLS_STATE_HOME, env.MLSTUDIO_HOME]) persistentPath(root, value);
  const dev = args.includes("--development");
  if (catalog.mode === "development" && !dev) throw Error("Development fixture package requires explicit --development; it is not a production release");
  if (catalog.mode !== "development" && dev) throw Error("Production/unconfigured packages cannot enable development fixtures");
  const entry = catalog.targets?.[platformTarget];
  if (!entry) throw Error(`Missing platform artifacts and trusted descriptor for ${platformTarget}. Production release metadata has not been configured for this package.`);
  const executable = ownedFile(root, entry.cli, "Rust supervisor");
  const trust = ownedFile(root, entry.trust, "trusted descriptor");
  const descriptor = JSON.parse(fs.readFileSync(trust, "utf8"));
  if (descriptor.application_version !== catalog.application_version || descriptor.target !== platformTarget || descriptor.development !== (catalog.mode === "development")) throw Error("Bundled descriptor differs from the package release/target/mode");
  const base = ["--managed", catalog.application_version, "--trust-file", trust, "--node", execPath];
  return { executable, args: [...base, ...args], abortArgs: [...base, ...(dev ? ["--development"] : []), "abort"], platform, action: args[actionIndex] };
}
function supervise(plan, { spawnImpl = spawn, host = process } = {}) {
  return new Promise(resolve => {
    const child = spawnImpl(plan.executable, plan.args, { stdio: "inherit", shell: false, detached: plan.platform !== "win32" });
    let stopping = false;
    function stop(signal) {
      if (stopping) return;
      stopping = true;
      if (plan.platform !== "win32") child.kill(signal);
      else if (signal === "SIGTERM" && plan.action === "start") {
        // Never emulate SIGINT using Windows TerminateProcess. Ask the existing
        // nonce/identity-protected control interface to stop its owned servers.
        const control = spawnImpl(plan.executable, plan.abortArgs, { stdio: "inherit", shell: false });
        control.on("error", error => console.error(`mls abort: ${error.message}`));
      }
      // Windows Ctrl+C/CTRL_BREAK already reaches the inherited console group,
      // including Rust. Keep Node alive until Rust completes owned cleanup.
    }
    const handlers = new Map(["SIGINT", "SIGTERM", ...(plan.platform === "win32" ? ["SIGBREAK"] : [])].map(signal => [signal, () => stop(signal)]));
    for (const [signal, handler] of handlers) host.on(signal, handler);
    function finish(code) {
      for (const [signal, handler] of handlers) host.removeListener(signal, handler);
      resolve(code);
    }
    child.once("error", error => { console.error(`mls: Cannot launch supervisor: ${error.message}`); finish(1); });
    child.once("close", (code, signal) => finish(code ?? (128 + (os.constants.signals[signal] || 1))));
  });
}
async function main() {
  try {
    const args = process.argv.slice(2);
    if (!args.length || (args.length === 1 && ["--help", "-h", "help"].includes(args[0]))) { console.log(HELP); return; }
    if (args.length === 1 && ["--version", "-V"].includes(args[0])) {
      const pkg = require("../package.json");
      console.log(`mls ${pkg.version} (npm launcher; application ${require("../release.json").application_version})`);
      return;
    }
    process.exitCode = await supervise(prepare(args));
  } catch (error) { console.error(`mls: ${error.message}`); process.exitCode = 1; }
}
module.exports = { main, prepare, supervise, target, PLATFORMS };
