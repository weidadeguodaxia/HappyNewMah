import { createContext, useEffect, useState } from "react";
import { ApiError } from "./api";
import type { Session } from "./types";
import { resourceChanged } from "./resourceEvents";

export type AuthorizationWait = {
  taskId: string;
  deviceId: string;
  deviceName: string;
  deadline: string;
  cancelRequested: boolean;
};
type PlatformState = {
  connected: boolean | null;
  waits: AuthorizationWait[];
  serverTime: string;
  receivedAt: number;
  available: boolean;
};
const initial: PlatformState = {
  connected: null, waits: [], serverTime: "", receivedAt: 0, available: false,
};
export const PlatformEvents = createContext<PlatformState>(initial);

// One channel per signed-in app, shared across pages and authorization banners.
// fetch allows HTTP 401 handling and cancellation without putting tokens in URLs.
export function usePlatformEvents(session: Session | null, onAuthError: (error: unknown) => void, onSession: (value: Session) => void) {
  const [state, setState] = useState(initial);
  useEffect(() => {
    setState(initial);
    if (!session) return;
    let stopped = false;
    let authenticated = true;
    let failures = 0;
    let controller: AbortController | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let watchdog: ReturnType<typeof setTimeout> | undefined;
    let lastEvent = 0;
    let connectedBefore = false;
    let needsRefresh = false;
    const lost = () => {
      needsRefresh = true;
      setState((old) => old.connected === false ? old : { ...old, connected: false });
    };
    const connect = async () => {
      if (stopped || !authenticated || controller) return;
      const abort = new AbortController();
      controller = abort;
      const watch = () => {
        clearTimeout(watchdog);
        watchdog = setTimeout(() => { lost(); abort.abort(); }, 30000);
      };
      watch();
      try {
        const response = await fetch("/api/events", {
          headers: { Accept: "text/event-stream" }, credentials: "same-origin",
          cache: "no-store", signal: abort.signal,
        });
        if (response.status === 401) {
          authenticated = false;
          onAuthError(new ApiError("登录已失效，请重新登录。", 401, "UNAUTHENTICATED"));
          return;
        }
        if (!response.ok || !response.body || !response.headers.get("content-type")?.includes("text/event-stream")) {
          throw new Error("Platform event stream unavailable");
        }
        let connectedThisTime = false;
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        while (!stopped) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          buffer = buffer.replace(/\r\n/g, "\n");
          if (buffer.length > 131072) throw new Error("Platform event too large");
          let end: number;
          while ((end = buffer.indexOf("\n\n")) >= 0) {
            const frame = buffer.slice(0, end);
            buffer = buffer.slice(end + 2);
            const lines = frame.split("\n");
            const name = lines.find((line) => line.startsWith("event:"))?.slice(6).trim();
            const body = lines.filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart()).join("\n");
            if (!body) continue;
            const data = JSON.parse(body);
            if (stopped || abort.signal.aborted) return;
            lastEvent = Date.now();
            watch();
            if (name === "auth-error") {
              authenticated = false;
              lost();
              onAuthError(new ApiError(data.message, data.status, data.code));
              return;
            }
            if (name === "platform") {
              if (data.ok !== true) throw new Error("Platform unavailable");
              failures = 0;
              if (!connectedThisTime) {
                connectedThisTime = true;
                if (connectedBefore) needsRefresh = true;
                connectedBefore = true;
              }
              if (needsRefresh) {
                needsRefresh = false;
                resourceChanged([{ topic: "all", owner: null }]);
              }
              setState((old) => old.connected === true ? old : { ...old, connected: true });
            } else if (name === "session") {
              onSession(data);
            } else if (name === "invalidate") {
              resourceChanged(data.changes);
            } else if (name === "authorization-waits") {
              setState((old) => ({ ...old, waits: data.waits, serverTime: data.serverTime,
                receivedAt: Date.now(), available: data.available === true }));
            }
          }
        }
      } catch {
        // A broken connection only changes status; it never resubmits an action.
      } finally {
        abort.abort();
        controller = null;
        clearTimeout(watchdog);
        if (!stopped && authenticated) {
          lost();
          const delay = Math.min(30000, 1000 * 2 ** Math.min(failures++, 5));
          if (navigator.onLine) retry = setTimeout(() => void connect(), delay + Math.random() * delay * 0.2);
        }
      }
    };
    const offline = () => { lost(); controller?.abort(); };
    const online = () => { clearTimeout(retry); void connect(); };
    const visible = () => {
      if (document.visibilityState !== "visible") return;
      resourceChanged([{ topic: "all", owner: null }]);
      if (Date.now() - lastEvent > 25000) {
        if (controller) controller.abort();
        else online();
      }
    };
    window.addEventListener("platform-connection-lost", lost);
    window.addEventListener("offline", offline);
    window.addEventListener("online", online);
    document.addEventListener("visibilitychange", visible);
    if (navigator.onLine) void connect();
    else lost();
    return () => {
      stopped = true;
      controller?.abort();
      clearTimeout(retry);
      clearTimeout(watchdog);
      window.removeEventListener("platform-connection-lost", lost);
      window.removeEventListener("offline", offline);
      window.removeEventListener("online", online);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [session?.user.id, session?.csrfToken, onAuthError, onSession]);
  return state;
}
