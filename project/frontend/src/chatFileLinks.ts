import { defaultUrlTransform } from "react-markdown";

// Local links belong to the conversation's container, never the SPA's router.
export function chatFileLink(value: string, owner: string, sessionId: string): string {
  if (!value || value.startsWith("#")) return value;
  if (/^(https?:|mailto:|tel:|\/\/)/i.test(value)) return defaultUrlTransform(value);
  let path = value;
  if (/^sandbox:\//i.test(path)) path = path.slice("sandbox:".length);
  else if (/^file:\/\//i.test(path)) {
    try {
      const url = new URL(path);
      if (url.hostname && url.hostname !== "localhost") return "";
      path = url.pathname;
    } catch { return ""; }
  } else if (/^[a-z][a-z\d+.-]*:/i.test(path)) return "";
  // Anchors/queries on an artifact are not part of its filesystem name.
  path = path.split(/[?#]/, 1)[0];
  try { path = decodeURIComponent(path); } catch { return ""; }
  if (!path || /[\u0000-\u001f\u007f\\]/.test(path) || path.split("/").includes("..")) return "";
  return `/api/codex/${encodeURIComponent(owner)}/chat/sessions/${encodeURIComponent(sessionId)}/files?path=${encodeURIComponent(path)}`;
}
