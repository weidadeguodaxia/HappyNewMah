import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    allowedHosts: ["hnm.151051.xyz"],
    headers: {
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "no-referrer",
      "X-Frame-Options": "DENY",
      // Vite/React inject inline refresh scripts and CSS in development mode.
      "Content-Security-Policy": [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self' wss://hnm.151051.xyz https://c.device.hnm.151051.xyz:23989",
        "object-src 'none'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
        "form-action 'self' https://c.device.hnm.151051.xyz:23989",
      ].join("; "),
    },
    hmr: {
      protocol: "wss",
      host: "hnm.151051.xyz",
      clientPort: 443,
      path: "/__vite_hmr",
    },
    // Only frontend sources and dependencies are public through the dev server.
    // Nginx sends API requests through the existing authenticated LAN entry.
    fs: {
      strict: true,
      allow: [
        fileURLToPath(new URL(".", import.meta.url)),
        fileURLToPath(new URL("../node_modules", import.meta.url)),
      ],
    },
  },
  build: { outDir: "dist", sourcemap: false },
});
