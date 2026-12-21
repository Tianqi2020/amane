/**
 * (fork) 局域网访问: dev server 监听所有地址, 谁能用按后端「允许访问的网段」放行 (判定见 `src/amane/api/client_access.py`).
 *
 * 页面、模块由 `lanAccessGuard` 拦; `/api` 由 `apiProxy` 带上真实地址转发, 后端再判一次. 两者缺一不可.
 */

import type { Plugin, ProxyOptions } from "vite";

const VERDICT_TTL_MS = 30_000;
const MAX_ENTRIES = 1024;

/** `/api` 的转发. 选项一改就可能让局域网请求被当成本机, 由 `vite-lan-access.test.ts` 守住. */
export function apiProxy(target: string): ProxyOptions {
  return {
    target,
    // 不改写 Host (上游是 true): 从局域网地址打开时浏览器不发 Sec-Fetch-Site (只在 https / localhost 发送),
    // 开着 API 口令时后端靠 Origin 与 Host 同源判断来源, 改写了就对不上.
    changeOrigin: false,
    ws: true,
    // 把浏览器的真实地址追加到 X-Forwarded-For. 没有它, 后端看到的全是 127.0.0.1, 网段限制失效.
    xfwd: true,
  };
}

/**
 * 本机直接放行; 别的地址拿去问后端: 以本机身份请求 /api/health 并附上 X-Forwarded-For, 后端按这个地址判定, 回 403 就拒绝.
 * 结果按地址缓存 30 秒, 改设置后最多 30 秒对页面生效 (/api 立即生效). 后端连不上或出错时不放行.
 */
export function lanAccessGuard(apiTarget: string): Plugin {
  const verdicts = new Map<string, { allowed: boolean; at: number }>();

  /** true 放行, false 后端拒绝, null 后端没回出结果. */
  async function ask(remote: string): Promise<boolean | null> {
    const hit = verdicts.get(remote);
    if (hit && Date.now() - hit.at < VERDICT_TTL_MS) return hit.allowed;
    try {
      const res = await fetch(`${apiTarget}/api/health`, {
        headers: { "x-forwarded-for": remote },
        signal: AbortSignal.timeout(3000),
      });
      if (res.status >= 500) return null;
      const allowed = res.status !== 403;
      if (verdicts.size >= MAX_ENTRIES) verdicts.clear();
      verdicts.set(remote, { allowed, at: Date.now() });
      return allowed;
    } catch {
      return null;
    }
  }

  return {
    name: "amane-lan-access-guard",
    apply: "serve",
    configureServer(server) {
      // 直接注册 (不返回函数) = 排在 vite 内部中间件 (含 /api 代理) 之前
      server.middlewares.use((req, res, next) => {
        const remote = req.socket.remoteAddress;
        if (isLoopback(remote)) {
          next();
          return;
        }
        // 地址为空 (连接已断) 不拿去问: 空的 X-Forwarded-For 会被后端忽略, 当成本机
        const verdict = remote ? ask(remote) : Promise.resolve(false);
        void verdict.then((allowed) => {
          if (allowed === true) {
            next();
            return;
          }
          res.statusCode = allowed === false ? 403 : 503;
          res.setHeader("content-type", "text/plain; charset=utf-8");
          res.end(
            allowed === false
              ? `来源地址 ${remote ?? ""} 不在允许访问的网段里, 已拒绝. 要放行: 在运行本服务的电脑上用 localhost 打开设置「系统 → 常规 → 访问」加上它所在的网段.`
              : "后端没有响应, 暂时只允许本机访问.",
          );
        });
      });

      // WebSocket 升级不经过上面的中间件. vite 的 HMR 连接只对带 Origin 的请求查令牌, 不带 Origin 的直接放行, 所以这里必须自己拦.
      // 升级事件是同步的, 用最近一次判定 (不看是否过期, 免得正常设备的重连被断); 没判定过的先断开并去问, 客户端重连时就有结果.
      server.httpServer?.prependListener("upgrade", (req, socket) => {
        const remote = req.socket.remoteAddress;
        if (isLoopback(remote)) return;
        const allowed = remote !== undefined && verdicts.get(remote)?.allowed === true;
        if (remote) void ask(remote);
        if (allowed) return;
        // 事件无法中止传播, vite 与代理的监听器仍会执行: 抹掉它们据以处理的内容, 使其什么都不做
        req.url = "/";
        delete req.headers["sec-websocket-protocol"];
        socket.destroy();
      });
    },
  };
}

function isLoopback(address: string | undefined): boolean {
  if (address === undefined) return false;
  return address === "::1" || address.startsWith("127.") || address.startsWith("::ffff:127.");
}
