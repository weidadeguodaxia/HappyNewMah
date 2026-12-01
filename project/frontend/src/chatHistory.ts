import { ApiError } from "./api";

// Both a finite older page and the live tail use the same read-only protocol.
// The server sends heartbeats even while the native history RPC is pending.
export async function readChatHistory<T>(
  path: string,
  signal: AbortSignal,
  receive: (value: T) => void,
) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal.addEventListener("abort", abort, { once: true });
  if (signal.aborted) abort();
  let timer: ReturnType<typeof setTimeout>;
  const touch = () => {
    clearTimeout(timer);
    timer = setTimeout(abort, 35000);
  };
  let complete = false;
  touch();
  try {
    const response = await fetch(path, {
      headers: { Accept: "text/event-stream" }, credentials: "same-origin",
      cache: "no-store", signal: controller.signal,
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new ApiError(data.error?.message || "读取历史消息失败", response.status, data.error?.code || "CHAT_UNAVAILABLE");
    }
    if (!response.body || !response.headers.get("content-type")?.includes("text/event-stream")) {
      throw new Error("浏览器无法读取历史消息流");
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    try {
      while (true) {
        const block = await reader.read();
        if (block.done) break;
        buffer += decoder.decode(block.value, { stream: true });
        buffer = buffer.replace(/\r\n/g, "\n");
        if (buffer.length > 1048576) throw new Error("历史消息流过大，请重新加载");
        let end: number;
        while ((end = buffer.indexOf("\n\n")) >= 0) {
          const frame = buffer.slice(0, end);
          buffer = buffer.slice(end + 2);
          const lines = frame.split("\n");
          const name = lines.find((line) => line.startsWith("event:"))?.slice(6).trim();
          const payload = lines.filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart()).join("\n");
          if (!payload) continue;
          const value = JSON.parse(payload);
          touch();
          if (signal.aborted) return;
          if (name === "error") throw new ApiError(value.message, value.status || 503, value.code);
          if (name === "messages") receive(value as T);
          if (name === "done") { complete = true; return; }
        }
      }
      if (!complete) throw new Error("历史消息连接中断，正在恢复接收…");
    } finally {
      await reader.cancel().catch(() => {});
    }
  } finally {
    controller.abort();
    clearTimeout(timer!);
    signal.removeEventListener("abort", abort);
  }
}
