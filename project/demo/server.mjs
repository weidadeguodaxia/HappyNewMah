import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = dirname(fileURLToPath(import.meta.url));
const port = Number(process.env.PORT || 4173);
const files = new Map([
  ["/", ["index.html", "text/html; charset=utf-8"]],
  ["/index.html", ["index.html", "text/html; charset=utf-8"]],
  ["/styles.css", ["styles.css", "text/css; charset=utf-8"]],
  ["/app.js", ["app.js", "text/javascript; charset=utf-8"]],
  ["/governance.js", ["governance.js", "text/javascript; charset=utf-8"]],
  ["/governance.css", ["governance.css", "text/css; charset=utf-8"]],
  ["/channels.js", ["channels.js", "text/javascript; charset=utf-8"]],
  ["/channels.css", ["channels.css", "text/css; charset=utf-8"]],
  ["/favicon.svg", ["favicon.svg", "image/svg+xml"]],
]);

createServer(async (request, response) => {
  if (!["GET", "HEAD"].includes(request.method)) {
    response.writeHead(405, { Allow: "GET, HEAD" }).end();
    return;
  }
  const file = files.get(new URL(request.url, "http://localhost").pathname);
  if (!file) return response.writeHead(404).end("Not found");
  try {
    const content = await readFile(join(root, file[0]));
    response.writeHead(200, {
      "Content-Type": file[1],
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    });
    response.end(request.method === "HEAD" ? undefined : content);
  } catch {
    response.writeHead(500).end("Unable to load demo");
  }
}).listen(port, "127.0.0.1", () => {
  console.log(`HappyNewMah demo → http://localhost:${port}`);
  console.log("Local demonstration data only. No Hermes process is started.");
});
