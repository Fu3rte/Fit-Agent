import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "node:path";

const portValue = process.env.FIT_AGENT_FRONTEND_PORT ?? "5173";
const frontendPort = Number(portValue);
if (!/^[0-9]+$/.test(portValue) || frontendPort < 1 || frontendPort > 65535) {
  throw new Error("FIT_AGENT_FRONTEND_PORT 必须是 1–65535 的整数");
}

const CHART_VENDOR_PREFIXES = ["recharts/", "d3-", "victory-vendor/"];
const MARKDOWN_VENDOR_PREFIXES = [
  "react-markdown/",
  "remark-",
  "mdast-",
  "micromark",
  "unist-",
  "hast-",
  "unified/",
  "vfile",
  "bail/",
  "trough/",
  "is-plain-obj/",
  "decode-named-character-reference/",
  "character-entities",
  "property-information/",
  "space-separated-tokens/",
  "comma-separated-tokens/",
];
const REACT_VENDOR_PREFIXES = [
  "react/",
  "react-dom/",
  "react-router/",
  "react-router-dom/",
  "scheduler/",
  "@tanstack/react-query/",
  "@tanstack/query-core/",
  "cookie/",
  "set-cookie-parser/",
];

function manualChunks(id: string): string | undefined {
  const normalized = id.replace(/\\/g, "/");
  const nodeModulesIndex = normalized.lastIndexOf("/node_modules/");
  if (nodeModulesIndex === -1) return undefined;
  const pkg = normalized.slice(nodeModulesIndex + "/node_modules/".length);
  if (CHART_VENDOR_PREFIXES.some((prefix) => pkg.startsWith(prefix))) {
    return "vendor-charts";
  }
  if (pkg.startsWith("@radix-ui/")) {
    return "vendor-radix";
  }
  if (MARKDOWN_VENDOR_PREFIXES.some((prefix) => pkg.startsWith(prefix))) {
    return "vendor-markdown";
  }
  if (pkg.startsWith("lucide-react/")) {
    return "vendor-icons";
  }
  if (REACT_VENDOR_PREFIXES.some((prefix) => pkg.startsWith(prefix))) {
    return "vendor-react";
  }
  return undefined;
}

// 开发用 Vite dev server；生产构建产物由后端 FastAPI 静态托管
// dev server 把 /api 反代到本地后端，浏览器始终同源，不需要 CORS 头。
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(import.meta.dirname, "./src"),
    },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks,
      },
    },
  },
  server: {
    port: frontendPort,
    strictPort: true,
    proxy: {
      "/api": { target: "http://127.0.0.1:8000", changeOrigin: true },
    },
  },
});
