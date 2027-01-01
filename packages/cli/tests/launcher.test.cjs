"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const crypto = require("node:crypto");
const { EventEmitter } = require("node:events");
const { prepare, supervise, target, PLATFORMS } = require("../lib/launcher.cjs");
function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "mls launcher spaces "));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  function entry(name, text) {
    fs.writeFileSync(path.join(root, name), text);
    return { path:name, bytes:Buffer.byteLength(text), sha256:crypto.createHash("sha256").update(text).digest("hex") };
  }
  const cli = entry("mls.exe", "fixture executable bytes");
  const trust = entry("trust.json", JSON.stringify({ application_version:"0.6.0", target:"windows-x64", development:false }));
  const catalog = { schema_version:1, application_version:"0.6.0", node_tested:["24.13.0"], mode:"production", targets:{ "windows-x64":{ cli, trust } } };
  const write = () => fs.writeFileSync(path.join(root, "release.json"), JSON.stringify(catalog));
  write();
  return {root, catalog, write, options:{root, platform:"win32", arch:"x64", nodeVersion:"24.13.0", execPath:"C:\\Node Space\\node.exe", env:{}}};
}
test("platform matrix exactly matches the existing runtime builder", () => {
  const config = require("../../../distribution/targets.json");
  assert.deepEqual(Object.values(PLATFORMS).sort(), Object.keys(config.targets).sort());
  assert.equal(require("../package.json").engines.node, config.node_version);
  assert.throws(() => target("linux", "arm64"), /Unsupported platform/);
  assert.throws(() => target("freebsd", "x64"), /Unsupported platform/);
});
test("passes the actual Node executable, pinned version/trust and literal arguments", t => {
  const f = fixture(t), args = ["start", "--home", path.join(os.tmpdir(), "workspace ; $ special"), "--offline"];
  const plan = prepare(args, f.options);
  assert.deepEqual(plan.args, ["--managed", "0.6.0", "--trust-file", fs.realpathSync(path.join(f.root, "trust.json")), "--node", f.options.execPath, ...args]);
});
test("missing artifacts, unsupported Node, tampering and path escape fail closed", t => {
  const f = fixture(t);
  assert.throws(() => prepare(["start"], {...f.options, nodeVersion:"24.14.0"}), /Unsupported Node/);
  assert.throws(() => prepare(["start"], {...f.options, platform:"linux"}), /Missing platform artifacts/);
  fs.appendFileSync(path.join(f.root, "mls.exe"), "modified");
  assert.throws(() => prepare(["start"], f.options), /integrity/);
  f.catalog.targets["windows-x64"].cli.path = "../outside"; f.write();
  assert.throws(() => prepare(["start"], f.options), /escapes/);
});
test("trusted descriptors cannot be substituted and protected selectors cannot override pins", t => {
  const f = fixture(t);
  for (const flag of ["--trust-file=evil", "--managed", "--node", "--repo", "--runtime-root", "--python", "--development"]) assert.throws(() => prepare(["start", flag], f.options));
  fs.appendFileSync(path.join(f.root, "trust.json"), " ");
  assert.throws(() => prepare(["start"], f.options), /integrity/);
});
test("persistent locations cannot be the npm package or npx cache", t => {
  const f = fixture(t);
  assert.throws(() => prepare(["start", "--home", path.join(f.root,"data")], f.options), /outside npm/);
  assert.throws(() => prepare(["start"], {...f.options, env:{MLS_STATE_HOME:path.join(os.tmpdir(),"_npx","cache","state")}}), /outside npm/);
});
test("development fixtures require explicit opt-in and matching descriptor mode", t => {
  const f = fixture(t); f.catalog.mode = "development"; f.write();
  assert.throws(() => prepare(["start"], f.options), /explicit --development/);
  assert.throws(() => prepare(["start", "--development"], f.options), /descriptor differs/);
});
test("forwards exit codes and interactive streams without a shell", async () => {
  const child = new EventEmitter(), host = new EventEmitter();
  const result = supervise({executable:"binary space", args:["one argument"], platform:"linux"}, {host, spawnImpl:(exe,args,options) => {
    assert.equal(exe,"binary space"); assert.deepEqual(args,["one argument"]); assert.equal(options.shell,false); assert.equal(options.stdio,"inherit");
    process.nextTick(() => child.emit("close", 37, null)); return child;
  }});
  assert.equal(await result, 37); assert.equal(host.listenerCount("SIGINT"), 0);
});
test("Unix interrupt forwards once; Windows console interrupt never force-kills Rust", async () => {
  for (const platform of ["linux", "win32"]) {
    const child = new EventEmitter(), host = new EventEmitter(), signals = [];
    child.kill = signal => signals.push(signal);
    const done = supervise({executable:"fixture", args:[], platform}, {host, spawnImpl:() => child});
    host.emit("SIGINT"); host.emit("SIGINT");
    assert.deepEqual(signals, platform === "linux" ? ["SIGINT"] : []);
    child.emit("close", 0, null); assert.equal(await done, 0);
  }
});

test("Windows termination requests owned abort instead of killing server processes", async () => {
  const child = new EventEmitter(), control = new EventEmitter(), host = new EventEmitter(), calls = [];
  child.kill = () => assert.fail("Windows must not use TerminateProcess for graceful shutdown");
  const done = supervise({executable:"fixture", args:["start"], abortArgs:["--managed","0.6.0","abort"], platform:"win32", action:"start"}, {host, spawnImpl:(exe,args) => { calls.push(args); return calls.length === 1 ? child : control; }});
  host.emit("SIGTERM");
  assert.deepEqual(calls[1], ["--managed","0.6.0","abort"]);
  child.emit("close", 0, null); assert.equal(await done, 0);
});
test("package keeps publication disabled and has no install-time acquisition hooks", () => {
  const pkg = require("../package.json");
  assert.equal(pkg.private,true);
  assert.ok(pkg.scripts.prepublishOnly.includes("Publication disabled"));
  for (const name of ["preinstall","install","postinstall"]) assert.equal(pkg.scripts[name],undefined);
  assert.equal(pkg.dependencies,undefined);
});

test("known Windows managed-Python semicolon state paths fail with actionable guidance", t => {
  const f = fixture(t);
  assert.throws(() => prepare(["start"], {...f.options, env:{MLS_STATE_HOME:"C:/runtime;split"}}), /semicolon.*state path/);
});

test("confirmed npm metadata prepares public access while publication stays blocked", () => {
  const pkg = require("../package.json");
  assert.equal(pkg.name,"@ml-studio/cli");
  assert.equal(pkg.bin.mls,"bin/mls.cjs");
  assert.equal(pkg.publishConfig.access,"public");
  assert.equal(pkg.publishConfig.registry,"https://registry.npmjs.org/");
  assert.equal(pkg.private,true);
  assert.deepEqual(pkg.os,["win32"]);
  assert.deepEqual(pkg.cpu,["x64"]);
});

test("package-root symlink aliases resolve trust canonically without rewriting user arguments", t => {
  const f = fixture(t), links = fixture(t), alias = path.join(links.root, "package alias");
  fs.symlinkSync(f.root, alias, process.platform === "win32" ? "junction" : "dir");
  const args = ["start", "--home", path.join(os.tmpdir(), "workspace ; $ literal")];
  const plan = prepare(args, {...f.options, root:alias});
  assert.equal(plan.args[3], fs.realpathSync(path.join(f.root,"trust.json")));
  assert.deepEqual(plan.args.slice(6), args);
});
test("a package-local symlink cannot redirect a matching binary outside the package", t => {
  const f = fixture(t), outside = fixture(t), link = path.join(f.root,"escape");
  fs.symlinkSync(outside.root, link, process.platform === "win32" ? "junction" : "dir");
  f.catalog.targets["windows-x64"].cli.path = "escape/mls.exe";
  f.write();
  assert.throws(() => prepare(["start"], f.options), /escapes the package/);
});
