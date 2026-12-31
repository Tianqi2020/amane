// (fork) Q452: 失败要说对原因, 代号不当缺依赖, UTC 存的时间能换成本机时间.
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { LoginGate } from "@/components/auth/login-gate";
import { SystemAlertsBanner } from "@/components/layout/system-alerts-banner";
import { localExpressionToUtc, utcExpressionToLocal } from "@/lib/cron";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

afterEach(() => vi.unstubAllGlobals());

describe("登录门", () => {
  it.each([
    [401, "auth.invalidToken"],
    [500, "auth.serverError"],
  ])("HTTP %s", async (status, key) => {
    vi.stubGlobal("fetch", async () => new Response("{}", { status }));
    await renderAt(
      "/page",
      <MantineProvider>
        <LoginGate onAuthed={() => {}} />
      </MantineProvider>,
    );
    const input = screen.getByPlaceholderText("auth.tokenPlaceholder");
    fireEvent.change(input, { target: { value: "x" } });
    await act(async () => {
      fireEvent.submit(input.closest("form") as HTMLFormElement);
    });
    expect(await screen.findByText(key)).toBeTruthy();
  });
});

describe("没登记的系统提示代号", () => {
  it("不说成缺依赖", async () => {
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async () =>
        new Response(
          JSON.stringify({
            items: [{ key: "x", code: "brand_new", severity: "warning", params: {} }],
          }),
          { headers: { "content-type": "application/json" } },
        )) as typeof fetch,
    });
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <SystemAlertsBanner />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("systemAlerts.unknown.title")).toBeTruthy();
    expect(screen.queryByText(/missingDependency/)).toBeNull();
  });
});

describe("按 UTC 存的定时时间", () => {
  it.each(["10 16 * * *", "0 2 * * 1,5"])("%s 换成本机时间再换回来不变", (utc) => {
    expect(localExpressionToUtc(utcExpressionToLocal(utc))).toBe(utc);
  });

  it("别的写法原样保留", () => {
    expect(localExpressionToUtc("*/5 * * * *")).toBe("*/5 * * * *");
  });
});
