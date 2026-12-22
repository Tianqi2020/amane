import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { LoginCard } from "@/components/cloud115/login-card";
import { renderAt } from "./route-harness";

interface Call {
  path: string;
  body: unknown;
}

const LOGIN = {
  user_id: "9",
  user_name: "tester",
  app: "tv",
  logged_in_at: "2026-01-01T00:00:00Z",
};
const REJECTED = { status: 422, body: { detail: "登录 115 失败: 用户名或密码错误" } };
const SMS_SENT = { status: 200, body: { state: "sms_sent", login: null } };
const DONE = { status: 200, body: { state: "done", login: LOGIN } };

/** 登录接口按顺序给应答, 设置保存总成功; 返回发出的请求. */
function serve(logins: { status: number; body: unknown }[]): Call[] {
  const calls: Call[] = [];
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(String(input), init);
      const text = await req.text();
      const path = new URL(req.url).pathname;
      calls.push({ path, body: text === "" ? null : JSON.parse(text) });
      const reply = path.includes("/login/") ? logins.shift() : { status: 200, body: {} };
      return new Response(JSON.stringify(reply?.body), {
        status: reply?.status ?? 500,
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
  return calls;
}

const show = (saved: boolean) =>
  renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <LoginCard login={null} loginApp="tv" passwordSaved={saved} />
    </QueryClientProvider>,
  );
const button = (text: string) => {
  const found = screen.getByText(text).closest("button");
  if (found === null) throw new Error(`没有按钮 ${text}`);
  return found;
};
const click = async (text: string) => {
  await act(async () => {
    button(text).click();
  });
};
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("LoginCard: 账号密码为主, 扫码备用", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("没存过: 填完才能提交, 先存设置再登录; 被拒时显示原因", async () => {
    const calls = serve([REJECTED]);
    await show(false);
    expect(button("login.byPassword").disabled).toBe(true);
    type("login.account", " user ");
    expect(button("login.byPassword").disabled).toBe(true);
    type("login.password", " pass word ");
    await click("login.byPassword");
    await waitFor(() =>
      expect(screen.getByTestId("cloud115-login-error").textContent).toContain("用户名或密码错误"),
    );
    expect(calls).toEqual([
      {
        path: "/api/config",
        // 账号去掉首尾空格, 密码原样
        body: { cloud115: { login_username: "user", login_password: " pass word " } },
      },
      { path: "/api/cloud115/login/password", body: null },
    ]);
  });

  it("存过: 一点就登录; 要短信验证码时提交验证码, 位数不对不能提交", async () => {
    const calls = serve([SMS_SENT, REJECTED, DONE]);
    await show(true);
    expect(screen.queryByLabelText("login.password")).toBeNull();
    await click("login.byPassword");
    await waitFor(() => expect(screen.getByLabelText("login.code")).toBeTruthy());
    type("login.code", "12a4");
    expect(button("login.submitCode").disabled).toBe(true);
    type("login.code", "123456");
    await click("login.submitCode");
    await waitFor(() => expect(screen.getByTestId("cloud115-login-error")).toBeTruthy());
    await click("login.submitCode");
    await waitFor(() => expect(calls).toHaveLength(3));
    expect(calls.map((call) => call.path)).toEqual([
      "/api/cloud115/login/password",
      "/api/cloud115/login/sms",
      "/api/cloud115/login/sms",
    ]);
    expect(calls[2]?.body).toEqual({ code: "123456" });
  });

  it("存过也能换账号密码, 取消后回到一键登录", async () => {
    serve([]);
    await show(true);
    await click("login.change");
    expect(screen.getByLabelText("login.password")).toBeTruthy();
    expect(button("login.byPassword").disabled).toBe(true);
    await click("login.cancel");
    expect(screen.queryByLabelText("login.password")).toBeNull();
    expect(button("login.byPassword").disabled).toBe(false);
  });
});
