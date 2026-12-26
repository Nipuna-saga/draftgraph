import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// This config file runs in Node, not the browser, so `process` is a real
// global here — but the project's tsconfig only pulls in vite/client's
// (browser-ish) types, so plain `process.env` fails to typecheck without
// @types/node. Declaring just what's used avoids pulling in that dependency
// for one line of config.
declare const process: { env: Record<string, string | undefined> };

// http://127.0.0.1:8000 for native dev (uvicorn on the host); the Docker
// Compose frontend service overrides this to http://api:8000 — containers
// reach each other by service name, not localhost.
const apiTarget = process.env.API_PROXY_TARGET || "http://127.0.0.1:8000";
const wsTarget = apiTarget.replace(/^http/, "ws");

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    // Needed so the Vite dev server accepts connections from outside the
    // container (Docker) — harmless for native dev, where it already binds
    // to all interfaces on 5173.
    host: true,
    // Proxy API calls to the FastAPI dev server so the browser sees a single
    // origin — sidesteps CORS entirely in development.
    proxy: {
      "/api": { target: apiTarget, changeOrigin: true },
      "/health": { target: apiTarget, changeOrigin: true },
      "/ws": { target: wsTarget, ws: true },
    },
  },
});
