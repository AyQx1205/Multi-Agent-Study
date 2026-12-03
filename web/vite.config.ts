import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vite";

// 产物直接进 app/static/app，由 FastAPI 挂 /app 托管：同源、零 CORS。
export default defineConfig({
  base: "/app/",
  plugins: [react(), tailwindcss()],
  build: {
    outDir: "../app/static/app",
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    port: 5174,
    proxy: Object.fromEntries(
      [
        "/auth",
        "/questions",
        "/submit",
        "/question",
        "/message",
        "/progress",
        "/events",
        "/conversations",
        "/attempts",
        "/reviews",
        "/reports",
        "/knowledge-graph",
        "/health",
        "/ws",
      ].map((prefix) => [
        prefix,
        { target: "http://127.0.0.1:8000", changeOrigin: true, ws: true },
      ]),
    ),
  },
});