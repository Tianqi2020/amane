import "@/i18n";
import "@mantine/core/styles.css";
import "@mantine/notifications/styles.css";
import "@/global.css";
import { createRouter } from "@tanstack/react-router";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { client } from "@/client/client.gen";
import { AppRoot } from "@/components/app-root"; // (fork)
import { NotFound } from "@/components/not-found"; // (fork)
import { RouteError } from "@/components/route-error"; // (fork)
import { apiFetch } from "@/lib/api-token";
import { initConnection } from "@/lib/connection";
import { installLastView } from "@/lib/last-view"; // (fork)
import { queryClient } from "@/lib/query-client";
import { shellEnvironment } from "@/lib/shell";
import { routeTree } from "./routeTree.gen";

// 支持 dvh 时替换 --amane-vh 的取值 (变量与默认值见 global.css).
// 判定用实测布局而不是 `CSS.supports`: 厂商自带的 WebView 可能在特性查询里声称支持 dvh 却算不出高度,
// 换过去会让依赖它的声明失效.
const viewportProbe = document.createElement("div");
viewportProbe.style.cssText = "position:absolute;height:100dvh;width:0;visibility:hidden";
document.body.appendChild(viewportProbe);
if (viewportProbe.offsetHeight > 0) {
  document.documentElement.style.setProperty("--amane-vh", "100dvh");
}
viewportProbe.remove();

// 视觉视口占位写入 --amane-vvh (高度) 与 --amane-vv-top (上沿), 供浮层定位.
// 变量与默认值见 global.css, 浮层为何不能按布局视口定位见 docs/dev/frontend.md.
const visualViewport = window.visualViewport;
if (visualViewport !== null) {
  // 只在整数变化时写入: 每次写入都会让整棵文档重算样式, 而软键盘动画与视口滚动期间该事件按帧触发.
  let publishedHeight = 0;
  let publishedTop = 0;
  const publishVisualViewport = (): void => {
    const height = Math.round(visualViewport.height);
    const top = Math.round(visualViewport.offsetTop);
    if (height === publishedHeight && top === publishedTop) return;
    publishedHeight = height;
    publishedTop = top;
    const root = document.documentElement.style;
    root.setProperty("--amane-vvh", `${height}px`);
    root.setProperty("--amane-vv-top", `${top}px`);
  };
  publishVisualViewport();
  visualViewport.addEventListener("resize", publishVisualViewport);
  visualViewport.addEventListener("scroll", publishVisualViewport);
}

// 壳内标记根元素: global.css 据此抑制内核的算法深色叠加. 桌面浏览器不加标记, 该规则不生效.
if (shellEnvironment() !== null) {
  document.documentElement.dataset.amaneShell = "";
}

// 基址恒为当前 origin: 开发时由 Vite 把 /api 代理到后端, 生产由后端托管 SPA.
// 不引入运行期 API 地址: 跨源会让 cookie 鉴权与 WS 握手失效 (见 docs/dev/android.md).
client.setConfig({ baseUrl: "", fetch: apiFetch });
initConnection(queryClient);

// 路由组件按路由拆分, 悬停/聚焦时预取对应 chunk, 点击后无需等待下载.
const router = createRouter({
  routeTree,
  scrollRestoration: true,
  defaultPreload: "intent",
  defaultErrorComponent: RouteError, // (fork)
  defaultNotFoundComponent: NotFound, // (fork)
});
installLastView(router); // (fork) 记住并恢复每页上次的选择

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}

const rootEl = document.getElementById("root");
if (!rootEl) throw new Error("Root element not found");

createRoot(rootEl).render(
  <StrictMode>
    <AppRoot router={router} />
  </StrictMode>,
);
