// (fork) Q443: 时间按本地格式显示; 补译确认钮不是危险色.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { PerformerFlagCard } from "@/components/metadata/performer-flag-card";
import { RetranslatePlotButton } from "@/components/metadata/retranslate-plot-button";
import i18n from "@/i18n";
import { confirm } from "@/lib/confirm";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => false) }));

function serve(body: (path: string) => unknown) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const url = new URL(input instanceof Request ? input.url : String(input));
      return new Response(JSON.stringify(body(url.pathname)), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const show = (node: React.ReactNode) =>
  renderAt("/page", <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>);

afterEach(cleanup);

describe("界面一致", () => {
  it("名单「上次成功」时间按本地格式", async () => {
    await i18n.changeLanguage("zh-CN");
    const at = "2026-12-30T09:12:34+00:00";
    serve((path) =>
      path.endsWith("/tasks")
        ? { items: [], total: 0 }
        : {
            enabled: true,
            movie_flags: {},
            sources: [{ source: "nhpedia", actors: 1, works: 2, last_success_at: at }],
          },
    );
    await show(<PerformerFlagCard />);
    const local = new Date(at).toLocaleString();
    expect(await screen.findByText((text) => text.includes(local))).toBeTruthy();
    expect(screen.queryByText((text) => text.includes(at))).toBeNull();
  });

  it("补译简介的确认不是危险操作", async () => {
    await i18n.changeLanguage("zh-CN");
    serve(() => ({ numbers: ["ABC-001"], submitted: 0 }));
    await show(<RetranslatePlotButton resolveIds={() => [1]} label="补译" />);
    await act(async () => screen.getByRole("button").click());
    await waitFor(() =>
      expect(confirm).toHaveBeenCalledWith(expect.objectContaining({ danger: false })),
    );
  });
});
