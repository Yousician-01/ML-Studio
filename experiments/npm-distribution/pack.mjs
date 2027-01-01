// Stage a private, dependency-free LOCAL package. No publication/download hooks.
import { copyFileSync, existsSync, mkdirSync, readFileSync, writeFileSync, chmodSync } from "node:fs";
import { createHash } from "node:crypto";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";

const [binaryArgument, destinationArgument] = process.argv.slice(2);
if (!binaryArgument || !destinationArgument) throw new Error("Usage: node pack.mjs <built-mls-binary> <new-staging-directory>");
const destination = resolve(destinationArgument);
if (existsSync(destination)) throw new Error("Use a new staging directory; this spike never replaces installations.");
const filename = process.platform === "win32" ? "mls.exe" : "mls";
mkdirSync(join(destination, "bin"), { recursive: true });
mkdirSync(join(destination, "vendor"));
const here = dirname(fileURLToPath(import.meta.url));
const identity = spawnSync(resolve(binaryArgument), ["--version"], { encoding: "utf8", shell: false });
const version = /^mls (\S+)\s*$/.exec(identity.stdout ?? "")?.[1];
if (identity.error || identity.status !== 0 || !version) throw new Error("Cannot read the supplied Rust CLI version.");
copyFileSync(join(here, "mls.cjs"), join(destination, "bin/mls.cjs"));
copyFileSync(resolve(binaryArgument), join(destination, "vendor", filename));
chmodSync(join(destination, "bin/mls.cjs"), 0o755);
chmodSync(join(destination, "vendor", filename), 0o755);
const bytes = readFileSync(join(destination, "vendor", filename));
writeFileSync(join(destination, "runtime.json"), JSON.stringify({
  schema: 1,
  platform: `${process.platform}-${process.arch}`,
  cli: { version, path: `vendor/${filename}`, sizeBytes: bytes.length, sha256: createHash("sha256").update(bytes).digest("hex") }
}, null, 2) + "\n");
writeFileSync(join(destination, "package.json"), JSON.stringify({
  name: "@ml-studio/distribution-poc", version: "0.0.0-poc", private: true,
  description: "Unpublished ML Studio distribution feasibility experiment",
  license: "Apache-2.0", engines: { node: ">=22.13.0" },
  os: [process.platform], cpu: [process.arch],
  bin: { mls: "bin/mls.cjs" }, files: ["bin/", "vendor/", "runtime.json", "LICENSE"]
}, null, 2) + "\n");
copyFileSync(new URL("../../LICENSE", import.meta.url), join(destination, "LICENSE"));
console.log(destination);
