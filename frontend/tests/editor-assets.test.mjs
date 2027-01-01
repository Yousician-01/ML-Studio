import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));

test("local Monaco assets use the exact pinned sanitizer and editor worker", () => {
  const manifest = JSON.parse(readFileSync(join(root, "package.json"), "utf8"));
  const editor = join(root, "node_modules/monaco-editor");
  const require = createRequire(join(editor, "package.json"));
  const sanitizer = readFileSync(join(dirname(require.resolve("dompurify")), "purify.es.mjs"));
  assert.ok(sanitizer.toString().includes(`DOMPurify ${manifest.overrides["monaco-editor"].dompurify}`));
  assert.deepEqual(readFileSync(join(editor, "esm/vs/base/browser/dompurify/dompurify.js")), sanitizer);
  const assets = join(editor, "min/vs/assets");
  const workers = readdirSync(assets).filter(name => /^editor\.worker-.*\.js$/.test(name));
  assert.equal(workers.length, 1);
  assert.deepEqual(readFileSync(join(root, "public/monaco/assets/editor.worker.js")), readFileSync(join(assets, workers[0])));
});
