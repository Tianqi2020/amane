// (fork) 记录分清是谁改的: 自动化浏览器的请求带头; 操作者在界面上的叫法.
import { afterEach, describe, expect, it, vi } from "vitest";
import i18n from "@/i18n";
import { apiFetch } from "@/lib/api-token";
import { operatorLabel } from "@/lib/operator-label";

const webdriver = (value: boolean) =>
  Object.defineProperty(navigator, "webdriver", { configurable: true, value });

afterEach(() => {
  webdriver(false);
  vi.unstubAllGlobals();
});

async function sentHeader(input: Request | string, init?: RequestInit): Promise<Headers> {
  let sent: Request | null = null;
  vi.stubGlobal("fetch", async (i: Request | string, o?: RequestInit) => {
    sent = new Request(i instanceof Request ? i : new URL(i, "http://localhost"), o);
    return new Response("{}");
  });
  await apiFetch(input, init);
  return (sent as unknown as Request).headers;
}

describe("apiFetch", () => {
  const request = () =>
    new Request("http://localhost/api/x", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });

  it("自动化浏览器带 X-Amane-Automated, 原有请求头不丢", async () => {
    webdriver(true);
    const fromRequest = await sentHeader(request());
    expect(fromRequest.get("X-Amane-Automated")).toBe("1");
    expect(fromRequest.get("Content-Type")).toBe("application/json");
    const fromUrl = await sentHeader("/api/x", { headers: { Accept: "text/plain" } });
    expect(fromUrl.get("X-Amane-Automated")).toBe("1");
    expect(fromUrl.get("Accept")).toBe("text/plain");
  });

  it("人用的浏览器不带", async () => {
    webdriver(false);
    expect((await sentHeader(request())).has("X-Amane-Automated")).toBe(false);
  });
});

describe("操作者的叫法", () => {
  it("界面、脚本 (带名字)、旧记录、其余各有说法", async () => {
    await i18n.changeLanguage("zh-CN");
    const t = i18n.getFixedT("zh-CN", "undo");
    expect(operatorLabel(t, "ui")).toBe("你在界面改的");
    expect(operatorLabel(t, "api:sync")).toBe("脚本或 Claude 调接口改的 (sync)");
    expect(operatorLabel(t, "user")).toBe("旧记录, 分不清是谁");
    expect(operatorLabel(t, "task:3")).toBe("程序自动");
  });
});
