// (fork) 登录只在「设置 › 账号与密钥」: 别处只放状态和链接.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { FilmCommunityCast } from "@/components/community-cast/community-cast";
import { ForumCard } from "@/components/forum/forum-card";
import { renderAt } from "./route-harness";

function serve(reply: unknown) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async () =>
      new Response(JSON.stringify(reply), {
        status: 200,
        headers: { "content-type": "application/json" },
      })) as typeof fetch,
  });
}

const show = (ui: ReactNode) =>
  renderAt("/page", <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>);

const press = async (text: string) => {
  await act(async () => {
    screen.getByText(text).closest("button")?.click();
  });
};

describe("别处不放登录入口", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("论坛下载设置: 只显示登录状态和去账号页的链接", async () => {
    serve({
      enabled: false,
      running: false,
      login: { state: "logged_out", last_login_at: null, window: { state: "idle" } },
      boards: [],
      tracking: { total: 0, active: 0, found: 0 },
      last_run: null,
    });
    const { history } = await show(<ForumCard />);
    await screen.findByText("forum:card.login.state.logged_out");
    expect(screen.queryByText("forum:card.login.button")).toBeNull();
    await press("forum:card.login.toSettings");
    expect(history.location.search).toContain("section=accounts");
    expect(history.location.search).toContain("block=forumAccount");
  });

  it("影片详情 FC2: 「去登录」到账号页那一行", async () => {
    serve({ applicable: true, cookie_configured: false, due: false, record: null });
    const { history } = await show(<FilmCommunityCast number="FC2-1234567" />);
    await screen.findByText("communityCast.film.needLogin");
    await press("communityCast.goLogin");
    expect(history.location.pathname).toBe("/settings");
    expect(history.location.search).toContain("section=accounts");
    expect(history.location.search).toContain("scraping.site_config.fc2ppvdb");
  });
});
