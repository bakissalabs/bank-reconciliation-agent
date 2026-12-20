import { defineConfig } from "vite";

// In development the API runs on its own port; in production FastAPI serves this build.
const api = "http://127.0.0.1:8000";

export default defineConfig({
  server: {
    proxy: Object.fromEntries(
      ["/reconcile", "/review", "/journal", "/decisions", "/health"].map((path) => [path, api]),
    ),
  },
});
