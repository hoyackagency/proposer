import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Where the dev server proxies /api to. In Docker this is the backend service
// (set via VITE_PROXY_TARGET); for local non-Docker dev it defaults to localhost.
const proxyTarget = process.env.VITE_PROXY_TARGET || "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    host: true,
    port: 5175,
    proxy: {
      "/api": {
        target: proxyTarget,
        changeOrigin: true,
      },
    },
  },
});
