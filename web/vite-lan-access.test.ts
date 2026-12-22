// @vitest-environment node
/** 真起一个空目录的 dev server 与一个假后端, 守住局域网访问的两半: 页面 / HMR 的放行, 以及 /api 转发时带的真实地址. */

import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer as createHttpServer, type IncomingMessage, type Server } from "node:http";
import { type AddressInfo, connect } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { apiProxy, lanAccessGuard } from "./vite-lan-access.ts";

const ALLOWED = "192.168.1.20";
const LATE = "192.168.1.21";
const DENIED = "10.0.0.5";
const LOOPBACK = "127.0.0.1";

let root: string;
let backend: Server;
let vite: ViteDevServer;
let port: number;
/** 新连接的来源地址: 测试只能从本机连, 在连接建立时改写成要模拟的地址. */
let remote = LOOPBACK;
let healthStatus: number | null = null;
let upgrades: IncomingMessage[] = [];

/** 与后端一致: 采信 X-Forwarded-For 最右边的地址, 没有这个头就是本机. */
function clientOf(req: IncomingMessage): string {
  const header = String(req.headers["x-forwarded-for"] ?? LOOPBACK);
  return header.split(",").at(-1)?.trim() ?? "";
}

beforeAll(async () => {
  root = mkdtempSync(path.join(tmpdir(), "amane-lan-"));
  writeFileSync(path.join(root, "index.html"), "<!doctype html><title>page</title>");
  backend = createHttpServer((req, res) => {
    const client = clientOf(req);
    res.statusCode = [LOOPBACK, ALLOWED, LATE].includes(client) ? 200 : 403;
    if (req.url === "/api/health" && healthStatus !== null) res.statusCode = healthStatus;
    res.end(
      JSON.stringify({ xff: req.headers["x-forwarded-for"] ?? null, host: req.headers.host }),
    );
  });
  backend.on("upgrade", (req, socket) => {
    upgrades.push(req);
    socket.end("HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n");
  });
  await new Promise<void>((done) => backend.listen(0, LOOPBACK, done));
  const target = `http://${LOOPBACK}:${(backend.address() as AddressInfo).port}`;
  vite = await createServer({
    configFile: false,
    root,
    logLevel: "silent",
    optimizeDeps: { noDiscovery: true },
    plugins: [lanAccessGuard(target)],
    server: { host: LOOPBACK, port: 0, proxy: { "/api": apiProxy(target) } },
  });
  const httpServer = vite.httpServer;
  if (!httpServer) throw new Error("dev server 没有 httpServer");
  httpServer.prependListener("connection", (socket) => {
    const address = remote;
    Object.defineProperty(socket, "remoteAddress", { get: () => address });
  });
  await vite.listen();
  port = (httpServer.address() as AddressInfo).port;
}, 30_000);

afterAll(async () => {
  await vite.close();
  await new Promise((done) => backend.close(done));
  rmSync(root, { recursive: true, force: true });
});

/** 发一段原始请求, 收到连接关闭为止; `firstChunk` = 收到首个数据块就结束 (升级成功的连接不会自己关). */
function raw(from: string, lines: string[], firstChunk = false): Promise<string> {
  remote = from;
  return new Promise((done) => {
    const socket = connect(port, LOOPBACK, () => socket.write(`${lines.join("\r\n")}\r\n\r\n`));
    let text = "";
    const finish = () => {
      socket.destroy();
      done(text);
    };
    socket.on("data", (chunk) => {
      text += chunk.toString();
      if (firstChunk) finish();
    });
    socket.on("close", finish);
    socket.on("error", finish);
  });
}

async function get(from: string, url: string, headers: string[] = []): Promise<string> {
  return raw(from, [
    `GET ${url} HTTP/1.1`,
    `Host: 192.168.1.2:5173`,
    "Connection: close",
    ...headers,
  ]);
}

function upgrade(from: string, url: string, protocol?: string, headers: string[] = []) {
  return raw(
    from,
    [
      `GET ${url} HTTP/1.1`,
      "Host: 192.168.1.2:5173",
      "Connection: Upgrade",
      "Upgrade: websocket",
      "Sec-WebSocket-Version: 13",
      "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
      ...(protocol ? [`Sec-WebSocket-Protocol: ${protocol}`] : []),
      ...headers,
    ],
    true,
  );
}

const status = (response: string) => Number(response.split(" ")[1] ?? 0);

describe("页面", () => {
  it("本机与允许的地址能打开, 其余 403", async () => {
    expect(status(await get(LOOPBACK, "/"))).toBe(200);
    expect(status(await get(ALLOWED, "/"))).toBe(200);
    expect(status(await get(DENIED, "/"))).toBe(403);
    expect(status(await get(DENIED, "/", [`X-Forwarded-For: ${LOOPBACK}`]))).toBe(403);
  });

  it("后端回不出结果时, 没判定过的地址 503, 本机照常", async () => {
    healthStatus = 500;
    try {
      expect(status(await get("192.168.1.30", "/"))).toBe(503);
      expect(status(await get(LOOPBACK, "/"))).toBe(200);
    } finally {
      healthStatus = null;
    }
  });
});

describe("/api 转发", () => {
  it("真实地址追加在 X-Forwarded-For 最右边, Host 不改写", async () => {
    const plain = await get(ALLOWED, "/api/x");
    expect(plain).toContain(`"xff":"${ALLOWED}"`);
    expect(plain).toContain('"host":"192.168.1.2:5173"');
    const forged = await get(ALLOWED, "/api/x", [`X-Forwarded-For: ${LOOPBACK}`]);
    expect(forged).toMatch(new RegExp(`"xff":"${LOOPBACK}, ?${ALLOWED}"`));
  });

  it("WebSocket 同样追加", async () => {
    upgrades = [];
    await get(ALLOWED, "/");
    await upgrade(ALLOWED, "/api/ws", undefined, [`X-Forwarded-For: ${LOOPBACK}`]);
    expect(upgrades.map(clientOf)).toEqual([ALLOWED]);
  });
});

describe("HMR WebSocket", () => {
  it("本机与允许的地址能连上", async () => {
    await get(ALLOWED, "/");
    expect(status(await upgrade(LOOPBACK, "/", "vite-hmr"))).toBe(101);
    expect(status(await upgrade(ALLOWED, "/", "vite-hmr"))).toBe(101);
  });

  it("被拒的地址连不上, 不带 Origin 或绕路径也一样, dev server 照常", async () => {
    await get(DENIED, "/");
    for (const url of ["/", "/api/..", "/api/ws", "//["]) {
      for (const protocol of ["vite-hmr", "vite-ping", undefined]) {
        expect(await upgrade(DENIED, url, protocol), `${url} ${protocol}`).toBe("");
      }
    }
    expect(status(await get(LOOPBACK, "/"))).toBe(200);
  });

  it("没判定过的地址先断开, 重连时按判定结果放行", { timeout: 10_000 }, async () => {
    expect(await upgrade(LATE, "/", "vite-hmr")).toBe("");
    await expect
      .poll(async () => status(await upgrade(LATE, "/", "vite-hmr")), { timeout: 5000 })
      .toBe(101);
  });
});
