import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 构建产物直接落到后端的静态目录, 这样生产环境同源、不需要配跨域。
// 开发时用 5173, /api 代理到 FastAPI(8787)。
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "../web/dist",
    emptyOutDir: true,
    chunkSizeWarningLimit: 900,
  },
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://127.0.0.1:8787", changeOrigin: true },
    },
  },
});
