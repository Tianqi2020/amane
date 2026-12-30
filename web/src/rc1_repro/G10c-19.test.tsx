// RC1 G10c-19: 前端按错误文字里有没有某个词决定引导. 这里用后端现在实际发的错误体逐个对: 账号停用时
// `POST /api/sites/{site}/login` 回的是 409 `{"detail":{"code":"account_suspended","suspended_until":…}}`
// (routes/site_cookies.py:360, 没有 message 字段). 前提: 账号被站点临时停用时点「登录」.
// 断言: 页面给出「账号停用中」的引导, 而不是笼统的「启动失败」. 另几种字符串错误体一并核对.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { notifications } from "@mantine/notifications";
import { afterEach, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { SiteCookiePanel } from "@/components/site-cookie/site-cookie-panel";
import i18n from "@/i18n";
import { renderAt } from "../lib/__tests__/route-harness";

afterEach(() => vi.restoreAllMocks());

it.each([
  [
    "missing_credentials",
    422,
    "missing_credentials",
    "settings:siteCookie.login.missingCredentials",
  ],
  ["unknown_exit", 422, "unknown_exit", "settings:siteCookie.login.unknownExit"],
  [
    "account_suspended",
    409,
    { code: "account_suspended", suspended_until: 1_800_000_000 },
    "settings:siteCookie.login.suspended",
  ],
])("shows the matching guidance for %s", async (_name, status, detail, key) => {
  const show = vi.spyOn(notifications, "show");
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const path = new URL(request.url).pathname;
      const json = (body: unknown, code = 200) =>
        new Response(JSON.stringify(body), {
          status: code,
          headers: { "Content-Type": "application/json" },
        });
      if (path.endsWith("/login") && request.method === "POST") return json({ detail }, status);
      if (path.endsWith("/cookies")) return json({ items: [], has_login_form: true });
      if (path.endsWith("/login")) return json({ state: "idle" });
      return new Promise<Response>(() => {});
    }) as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <SiteCookiePanel site="javdb" />
    </QueryClientProvider>,
  );
  fireEvent.click(
    await screen.findByRole("button", { name: i18n.t("settings:siteCookie.login.button") }),
  );
  await waitFor(() => expect(show).toHaveBeenCalled());
  expect(show.mock.calls[0][0].message).toBe(i18n.t(key as "settings:siteCookie.login.suspended"));
});
