import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import ts from "typescript";

function mount(enabled, status = 204, capabilityStatus = 200) {
  let effect;
  let expired = false;
  let tick;
  const events = new Map();
  const calls = [];
  const source = fs.readFileSync("src/components/playground-presence.tsx", "utf8");
  const code = ts.transpileModule(source, { compilerOptions: {
    jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS,
  }}).outputText;
  const exports = {};
  const context = { exports, AbortController, AbortSignal,
    require: name => name === "react" ? {
      useEffect: fn => { effect = fn; }, useState: () => [false, value => { expired = value; }],
    } : { jsx: () => null, jsxs: () => null },
    fetch: async (url, options) => {
      calls.push([url, options]);
      return url.endsWith("/presence") ? { ok: capabilityStatus === 200, status: capabilityStatus, json: async () => ({ enabled }) } : { status };
    },
    window: { setInterval: fn => { tick = fn; return 1; }, clearInterval: () => { tick = null; },
      addEventListener: (name, fn) => events.set(name, fn), removeEventListener: name => events.delete(name) },
    document: { addEventListener: (name, fn) => events.set(name, fn), removeEventListener: name => events.delete(name) },
  };
  vm.runInNewContext(code, context);
  exports.PlaygroundPresence();
  const cleanup = effect();
  return { calls, events, cleanup, tick: () => tick?.(), expired: () => expired };
}
const settle = () => new Promise(resolve => setImmediate(resolve));

test("ordinary local deployments send no recurring presence requests", async () => {
  const mounted = mount(false);
  await settle(); mounted.tick(); await settle();
  assert.equal(mounted.calls.length, 1);
  mounted.cleanup(); assert.equal(mounted.events.size, 0);
});
test("public mount, reconnect and timer send owner heartbeats and stop after expiry", async () => {
  const mounted = mount(true, 410);
  await settle();
  assert.equal(mounted.expired(), true);
  assert.equal(mounted.calls[1][0], "/__controller/session/heartbeat");
  assert.equal(mounted.calls[1][1].credentials, "same-origin");
  mounted.tick(); mounted.events.get("online")(); await settle();
  assert.equal(mounted.calls.length, 2);
  mounted.cleanup();
});
test("public heartbeat repeats across timer and focus without tab-close termination", async () => {
  const mounted = mount(true);
  await settle(); mounted.tick(); await settle();
  mounted.events.get("focus")(); await settle();
  assert.equal(mounted.calls.length, 4);
  assert.ok(mounted.calls.slice(1).every(([, options]) => options.method === "POST"));
  mounted.cleanup(); mounted.tick(); await settle();
  assert.equal(mounted.calls.length, 4);
});


test("source-free local 404 capability stops probes across timer, focus and reconnect", async () => {
  const mounted = mount(false, 204, 404);
  await settle();
  for (let i = 0; i < 3; i++) {
    mounted.tick();
    mounted.events.get("focus")();
    mounted.events.get("online")();
    await settle();
  }
  assert.equal(mounted.calls.length, 1);
  assert.equal(mounted.expired(), false);
  mounted.cleanup();
});
