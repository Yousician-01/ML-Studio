"use client";

import { useEffect, useState } from "react";

export function PlaygroundPresence() {
  const [expired, setExpired] = useState(false);
  useEffect(() => {
    let disposed = false;
    let enabled = false;
    let known = false;
    let pending = false;
    const controller = new AbortController();
    async function heartbeat() {
      if (pending || disposed) return;
      pending = true;
      try {
        if (!known) {
          const capability = await fetch("/__controller/presence", {
            cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
          });
          if (capability.ok) {
            enabled = (await capability.json()).enabled === true;
            known = true;
          } else if (capability.status === 404) {
            known = true;
          }
        }
        if (!enabled || disposed) return;
        const response = await fetch("/__controller/session/heartbeat", {
          method: "POST", credentials: "same-origin", cache: "no-store",
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
        });
        if ((response.status === 404 || response.status === 410) && !disposed) {
          enabled = false;
          setExpired(true);
        }
      } catch { /* Reconnect and the next tick retry transient failures. */ }
      finally { pending = false; }
    }
    void heartbeat();
    const timer = window.setInterval(() => { void heartbeat(); }, 30000);
    const reconnect = () => { void heartbeat(); };
    window.addEventListener("online", reconnect);
    window.addEventListener("focus", reconnect);
    document.addEventListener("visibilitychange", reconnect);
    return () => {
      disposed = true;
      controller.abort();
      window.clearInterval(timer);
      window.removeEventListener("online", reconnect);
      window.removeEventListener("focus", reconnect);
      document.removeEventListener("visibilitychange", reconnect);
    };
  }, []);
  return expired ? <div role="alert">Your playground session has expired. <a href="/__controller">Return to the launcher</a></div> : null;
}
