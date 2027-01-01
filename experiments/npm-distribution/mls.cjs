#!/usr/bin/env node
// Unpublished spike: delegate to the real Rust CLI; never implement a server.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const { spawnSync } = require("node:child_process");

try {
  const root = path.dirname(__dirname);
  const manifest = JSON.parse(fs.readFileSync(path.join(root, "runtime.json"), "utf8"));
  const platform = `${process.platform}-${process.arch}`;
  const entry = manifest.cli;
  if (manifest.schema !== 1 || manifest.platform !== platform) {
    throw new Error(`No tested CLI artifact for ${platform} in this proof of concept.`);
  }
  const executable = fs.realpathSync(path.resolve(root, entry.path));
  const relative = path.relative(fs.realpathSync(root), executable);
  if (!relative || relative === ".." || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) {
    throw new Error("CLI artifact must be contained in the package.");
  }
  const bytes = fs.readFileSync(executable);
  if (bytes.length !== entry.sizeBytes || crypto.createHash("sha256").update(bytes).digest("hex") !== entry.sha256) {
    throw new Error("CLI artifact integrity check failed; reinstall the local proof of concept.");
  }
  const result = spawnSync(executable, process.argv.slice(2), { stdio: "inherit", shell: false });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
} catch (error) {
  console.error(`mls distribution spike: ${error.message}`);
  process.exitCode = 1;
}
