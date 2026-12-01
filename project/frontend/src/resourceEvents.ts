import { useEffect, useRef } from "react";

export type ResourceChange = { topic: string; owner: string | null };
const eventName = "hm-resource-change";

export function resourceChanged(changes: ResourceChange[]) {
  window.dispatchEvent(new CustomEvent(eventName, { detail: changes }));
}

// Merge bursts, serialize reads, and remember changes received during a read
// or while hidden/temporarily paused. No periodic requests or catch-up timers.
export function useResourceRefresh(
  topics: string[], callback: () => Promise<unknown>, owner?: string,
  enabled = true,
) {
  const current = useRef({ callback, enabled });
  current.current = { callback, enabled };
  const resume = useRef<() => void>(() => {});
  const key = topics.join(",");
  useEffect(() => {
    let stopped = false, dirty = false, running = false, queued = false;
    const drain = async () => {
      if (stopped || running || !dirty || document.hidden || !current.current.enabled) return;
      running = true;
      dirty = false;
      try { await current.current.callback(); }
      catch { /* Pages own their error and authentication UI. */ }
      finally {
        running = false;
        if (!stopped && dirty) schedule();
      }
    };
    const schedule = () => {
      if (queued || stopped) return;
      queued = true;
      queueMicrotask(() => { queued = false; void drain(); });
    };
    const receive = (event: Event) => {
      const changes = (event as CustomEvent<ResourceChange[]>).detail;
      if (!changes.some((c) => (c.topic === "all" || key.split(",").includes(c.topic)) &&
        (!owner || c.owner === null || c.owner === owner))) return;
      dirty = true;
      schedule();
    };
    resume.current = schedule;
    window.addEventListener(eventName, receive);
    document.addEventListener("visibilitychange", schedule);
    return () => {
      stopped = true;
      window.removeEventListener(eventName, receive);
      document.removeEventListener("visibilitychange", schedule);
    };
  }, [key, owner]);
  useEffect(() => { if (enabled) resume.current(); }, [enabled]);
}
