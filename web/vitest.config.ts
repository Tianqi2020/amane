import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// (fork) 前端单元测试: 只放不依赖浏览器的逻辑与路由 hook (jsdom + 内存路由), 不起 dev server.
// 例外: vite-lan-access.test.ts 测的就是 dev server 的放行与转发, 在 node 环境起一个空目录的最小 dev server.
export default defineConfig({
  resolve: { alias: { "@": path.resolve(path.dirname(fileURLToPath(import.meta.url)), "src") } },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}", "vite-lan-access.test.ts"],
  },
});
