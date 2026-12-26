// (fork) 修改记录: 界面上不露设置路径、表名、列名、状态码.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { UndoRecordsPanel } from "@/components/undo/undo-records-panel";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

const item = (id: number, kind: string, title: string) => ({
  id,
  kind,
  title,
  origin: "user",
  created_at: "2026-01-01T00:00:00Z",
  batch: null,
  restored_at: null,
  restored_note: null,
  blocked_reason: null,
});

const change = (table: string, columns: [string, string | null, string | null][]) => ({
  table,
  op: "update",
  id: "1",
  label: "ABC-001",
  columns: columns.map(([column, before, after]) => ({ column, before, after, secret: false })),
});

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });

function serve() {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const path = new URL(input instanceof Request ? input.url : input).pathname;
      if (path === "/api/undo/1/restore") {
        return json({
          already: false,
          restored: 0,
          record_id: null,
          notes: [],
          missing: [
            { table: "compilation_links", id: "3", reason: "留档里缺现在必填的列: metadata_id" },
          ],
          skipped: [{ table: "media_files", id: "4", column: "status", reason: "之后又改过" }],
        });
      }
      if (path === "/api/undo/1") {
        return json({
          ...item(1, "film_update", "改影片"),
          archive_missing: false,
          truncated: false,
          changes: [
            change("media_files", [
              ["status", "SCRAPED", "PENDING"],
              ["metadata_id", "19", null],
              ["brand_new_column", "a", "b"],
            ]),
            change("compilation_links", []),
            change("brand_new_table", []),
          ],
        });
      }
      return json({
        total: 2,
        total_bytes: 0,
        items: [
          item(1, "film_update", "改影片"),
          item(
            2,
            "config_change",
            '改设置: name_zh.nfo_series "original" → "zh_reliable"; discard.keys 已改; name_zh.gone.x 1 → 2; name_zh.nfo_series "old_folder_name" → "my_own_value"',
          ),
        ],
      });
    }) as typeof fetch,
  });
}

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const text = () => document.body.textContent ?? "";

describe("修改记录不露内部代号", () => {
  it("标题里的设置项、改了什么里的表列和状态都用界面上的叫法", async () => {
    await i18n.changeLanguage("zh-CN");
    serve();
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <UndoRecordsPanel />
      </QueryClientProvider>,
    );
    await screen.findByText("改影片");
    expect(text()).toContain("名称中文版 › 系列 (含合集名) 原名 → 中文版 (只用可靠的, 不用机翻)");
    expect(text()).toContain("弃置 › ");
    expect(text()).toContain("设置项 1 → 2");
    // 用户自己填的值原样, 不盖成「其他状态」
    expect(text()).toContain('系列 (含合集名) "old_folder_name" → "my_own_value"');

    // 设置记录的内容已在标题里, 只有影片那条能展开
    expect(screen.getAllByText("改了什么")).toHaveLength(1);
    await act(async () => fireEvent.click(screen.getAllByText("改了什么")[0]));
    await screen.findByText(/已刮削/);
    expect(text()).toContain("状态: 已刮削 → 待处理");
    expect(text()).toContain("影片编号: 19 → (空)");
    expect(text()).toContain("其他项: a → b");
    expect(text()).toContain("总集编收录");
    expect(text()).toContain("其他内容");
    for (const code of [
      "nfo_series",
      "zh_reliable",
      "discard.keys",
      "metadata_id",
      "SCRAPED",
      "_links",
    ])
      expect(text()).not.toContain(code);
  });
});
