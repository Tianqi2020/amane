// (fork) 「暂时找不到」的详情面板与数据页一节.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { NosourceSection } from "@/components/data-usage/nosource-section";
import { SourceGapPanel } from "@/components/metadata/source-gap-panel";
import { renderAt } from "./route-harness";

function mount(node: ReactNode, body: unknown, onRequest?: () => void) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async () => {
      onRequest?.();
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
  return renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>,
  );
}

describe("暂时找不到", () => {
  it("详情面板: 逐站结果、出口、还没问的站与再试按钮", async () => {
    await mount(<SourceGapPanel metadataId={1} />, {
      items: [
        {
          item: "trailer",
          state: "partial",
          kind: "dead_urls",
          max_auto_retries: 3,
          auto_retries: 1,
          unasked: ["javbus"],
          resources: [],
          urls: [{ url: "https://a.test/t.mp4", outcome: "gone", state: "dead", site: "r18dev" }],
          sites: [
            { site: "dmm", role: "main", outcome: "not_found", how: "direct", exit: "tokyo" },
          ],
        },
      ],
    });
    expect(await screen.findByText("dmm")).toBeTruthy();
    expect(screen.getByText("https://a.test/t.mp4")).toBeTruthy();
    expect(screen.getByRole("button", { name: "sourceGaps.retryAll" })).toBeTruthy();
    expect(screen.getByText("sourceGaps.state.partial")).toBeTruthy();
  });

  it("这里没有要再试的时 (上限 0) 不显示已再试次数", async () => {
    await mount(<SourceGapPanel metadataId={1} />, {
      items: [
        {
          item: "trailer",
          state: "failed",
          max_auto_retries: 0,
          auto_retries: 0,
          unasked: [],
          resources: [],
          sites: [],
          urls: [],
        },
      ],
    });
    expect(await screen.findByText("sourceGaps.state.failed")).toBeTruthy();
    expect(screen.queryByText(/sourceGaps\.retries/)).toBeNull();
  });

  it("完整度全是「有」时不请求逐项记录", async () => {
    let requests = 0;
    await mount(
      <>
        <SourceGapPanel
          metadataId={1}
          entries={[{ item: "trailer", state: "present", required: true }]}
        />
        <span>mounted</span>
      </>,
      { items: [] },
      () => requests++,
    );
    expect(await screen.findByText("mounted")).toBeTruthy();
    expect(requests).toBe(0);
  });

  it("下载记录没取到时写明, 不当成没有次数", async () => {
    await mount(<SourceGapPanel metadataId={1} />, {
      items: [
        {
          item: "trailer",
          state: "partial",
          max_auto_retries: 3,
          auto_retries: 0,
          unasked: [],
          resources: [],
          sites: [],
          urls: [
            { url: "https://a.test/u.mp4", outcome: "gone", state: "dead", history_missing: true },
          ],
        },
      ],
    });
    expect(await screen.findByText(/sourceGaps\.historyMissing/)).toBeTruthy();
  });

  it("数据页: 按资料项的部数、全部再试与重新盘点", async () => {
    await mount(
      <NosourceSection
        summary={{
          items: [{ item: "trailer", nosource: 5, partial: 2 }],
          waiting: { new_source: 4 },
          scanned_at: null,
        }}
      />,
      {},
    );
    expect(await screen.findByText("5")).toBeTruthy();
    expect(screen.getByRole("button", { name: "nosource.retry" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "nosource.rescan" })).toBeTruthy();
  });
});
