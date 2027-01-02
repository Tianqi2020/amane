// (fork) 写请求因界面令牌被拒 (403 + UI_STATE_HEADER) 时: 重取令牌, 用同一份请求体字节再发一次.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const refreshUiToken = vi.hoisted(() => vi.fn());
const getUiToken = vi.hoisted(() => vi.fn());

vi.mock("@/lib/ui-session", async (orig) => ({
  ...(await orig<typeof import("@/lib/ui-session")>()),
  getUiToken,
  refreshUiToken,
}));

import { apiFetch } from "@/lib/api-token";
import { UI_PAIRING_REQUIRED_EVENT, UI_STATE_HEADER, UI_TOKEN_HEADER } from "@/lib/ui-session";

interface Seen {
  method: string;
  token: string | null;
  body: string;
}

let seen: Seen[];
let responses: Response[];
let pairing: number;
const onPairing = () => {
  pairing += 1;
};

const rejected = () => new Response("{}", { status: 403, headers: { [UI_STATE_HEADER]: "stale" } });

beforeEach(() => {
  seen = [];
  pairing = 0;
  getUiToken.mockReturnValue("old-token");
  refreshUiToken.mockResolvedValue("new-token");
  window.addEventListener(UI_PAIRING_REQUIRED_EVENT, onPairing);
  vi.stubGlobal("fetch", async (i: Request | string, o?: RequestInit) => {
    const req = new Request(i instanceof Request ? i : new URL(i, "http://localhost"), o);
    seen.push({
      method: req.method,
      token: req.headers.get(UI_TOKEN_HEADER),
      body: req.method === "GET" ? "" : await req.text(),
    });
    return responses.shift() ?? new Response("{}");
  });
});

afterEach(() => {
  window.removeEventListener(UI_PAIRING_REQUIRED_EVENT, onPairing);
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const post = () =>
  new Request("http://localhost/api/x", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ a: "中文", n: 1 }),
  });

describe("写请求被界面令牌拒绝后的重发", () => {
  it("第二次发同一份请求体字节, 令牌换成新的", async () => {
    responses = [rejected(), new Response("{}", { status: 200 })];
    const resp = await apiFetch(post());
    expect(resp.status).toBe(200);
    expect(refreshUiToken).toHaveBeenCalledTimes(1);
    expect(seen).toHaveLength(2);
    expect(seen[0].token).toBe("old-token");
    expect(seen[1].token).toBe("new-token");
    expect(seen[0].body).toBe(JSON.stringify({ a: "中文", n: 1 }));
    expect(seen[1].body).toBe(seen[0].body);
    expect(pairing).toBe(0);
  });

  it("两次都被拒: 派发请用户配对的事件", async () => {
    responses = [rejected(), rejected()];
    const resp = await apiFetch(post());
    expect(resp.status).toBe(403);
    expect(seen).toHaveLength(2);
    expect(pairing).toBe(1);
  });

  it("403 不带会话头 (别的原因被拒) 不重发、不派发", async () => {
    responses = [new Response("{}", { status: 403 })];
    await apiFetch(post());
    expect(seen).toHaveLength(1);
    expect(refreshUiToken).not.toHaveBeenCalled();
    expect(pairing).toBe(0);
  });

  it("GET 原样透传: 不读请求体、不带令牌、不重取", async () => {
    responses = [rejected()];
    const resp = await apiFetch("/api/x");
    expect(resp.status).toBe(403);
    expect(seen).toEqual([{ method: "GET", token: null, body: "" }]);
    expect(refreshUiToken).not.toHaveBeenCalled();
    expect(pairing).toBe(0);
  });
});
