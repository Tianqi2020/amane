// (fork) 修改记录相关界面: 字段改动写成人话, 确认按钮写要做的动作, 类别改动用「待审」的叫法.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { GenreCanonBody } from "@/components/metadata/genre-canon-panel";
import { FieldChanges } from "@/components/provenance/field-changes";
import { AutoReverts } from "@/components/undo/auto-reverts";
import { UndoRecordsPanel } from "@/components/undo/undo-records-panel";
import i18n from "@/i18n";
import { confirm } from "@/lib/confirm";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => false) }));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

function serve(routes: Record<string, unknown>) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const path = new URL(input instanceof Request ? input.url : input).pathname;
      if (!(path in routes)) return new Response("{}", { status: 404 });
      return new Response(JSON.stringify(routes[path]), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const mount = (ui: React.ReactNode, url = "/page") =>
  renderAt(
    url,
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      {ui}
    </QueryClientProvider>,
  );

const text = () => document.body.textContent ?? "";

beforeAll(async () => {
  await i18n.changeLanguage("zh-CN");
});

describe("字段改动", () => {
  it("字段名、来源、列表都写成界面上的叫法", async () => {
    serve({
      "/api/provenance/field-changes/1": {
        items: [
          {
            changed_at: "2026-01-01T00:00:00Z",
            field: "thumb_urls",
            before: ["a.jpg", "b.jpg"],
            after: null,
            source: "manual",
          },
        ],
      },
    });
    await mount(<FieldChanges metadataId={1} />);
    await screen.findByText("缩略图网址");
    expect(text()).toContain("a.jpg, b.jpg");
    expect(screen.getByText("手动")).toBeTruthy();
    expect(text()).not.toContain("thumb_urls");
  });

  it("读取失败时显示错误和重试, 不当成没有改动", async () => {
    serve({});
    await mount(<FieldChanges metadataId={1} />);
    expect(await screen.findByRole("button", { name: "重试" })).toBeTruthy();
    expect(text()).toContain("读取字段改动失败");
  });
});

describe("撤销自动处理", () => {
  it("确认按钮写的是要做的动作", async () => {
    serve({ "/api/maintenance/rescue-filled": { count: 2, seen: "v1" } });
    await mount(<AutoReverts />);
    fireEvent.click(screen.getByRole("button", { name: "撤销自动处理" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "恢复已自动关闭的失败记录" }));
    await waitFor(() =>
      expect(confirm).toHaveBeenLastCalledWith(
        expect.objectContaining({ title: "恢复已自动关闭的失败记录", confirmLabel: "恢复" }),
      ),
    );
  });
});

describe("修改记录筛选", () => {
  it("从地址带出搜索词, 没有结果时可以清空筛选", async () => {
    serve({ "/api/undo": { total: 0, total_bytes: 0, items: [] } });
    const { history } = await mount(<UndoRecordsPanel />, '/page?q="abc"&state="restored"');
    const clear = await screen.findByRole("button", { name: "清空筛选" });
    expect((screen.getByRole("textbox") as HTMLInputElement).value).toBe("abc");
    fireEvent.click(clear);
    await waitFor(() => expect(history.location.search).toBe(""));
  });
});

describe("类别改动", () => {
  it("改动前后用「待审」页签的叫法", async () => {
    serve({
      "/api/genres/changes": [
        {
          id: 1,
          log: "genre_mapping",
          actor: "ui",
          source_name: "某标签",
          change: "changed",
          before: { action: "keep", code: null, keep_name: null },
          after: { action: "map", code: "g1", keep_name: null },
          created_at: "2026-01-01T00:00:00Z",
        },
      ],
      "/api/genres": { items: [{ code: "g1", ja: "ジャンル", zh_cn: "类别甲" }] },
    });
    await mount(<GenreCanonBody />);
    fireEvent.click(screen.getByRole("tab", { name: "类别改动" }));
    await screen.findByText("某标签");
    await screen.findByText("映射到: 类别甲 (ジャンル)");
    expect(screen.getByText("保留为独立分类")).toBeTruthy();
  });

  it("刷新失败时旧记录照常列出, 错误摆在上面", async () => {
    const routes: Record<string, unknown> = {
      "/api/genres/changes": [
        {
          id: 1,
          log: "tag_translation",
          actor: "ui",
          source_name: "某标签",
          change: "changed",
          before: null,
          after: { translated: "译名甲" },
          created_at: "2026-01-01T00:00:00Z",
        },
      ],
      "/api/genres": { items: [] },
    };
    serve(routes);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await renderAt(
      "/page",
      <QueryClientProvider client={client}>
        <GenreCanonBody />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("tab", { name: "类别改动" }));
    await screen.findByText("某标签");
    delete routes["/api/genres/changes"];
    await client.refetchQueries();
    expect(await screen.findByRole("button", { name: "重试" })).toBeTruthy();
    expect(screen.getByText("某标签")).toBeTruthy();
  });
});
