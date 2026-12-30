import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeAll, beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { CastChangeItem, CostarItem } from "@/client/types.gen";
import {
  ActorCastChanges,
  CastChangesPanel,
  CastChangesTable,
} from "@/components/lineage/cast-changes-table";
import { ResultDetail } from "@/components/lineage/recompute-panel";
import { CostarEvidence } from "@/components/reviews/costar-evidence";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

const change = (patch: Partial<CastChangeItem> = {}): CastChangeItem => ({
  id: 1,
  occurred_at: "2026-12-20T00:00:00+00:00",
  created_at: "2026-12-20T00:00:00+00:00",
  current: true,
  metadata_id: 3,
  number: "ABC-123",
  variant: "",
  person: "架空甲",
  person_key: "name:架空甲",
  change: "removed",
  track: "cast",
  before_list: ["架空甲"],
  after_list: [],
  reason: "page_counter",
  reason_text: "有反证：架空说明",
  certainty: "reconstructed",
  source: "scrape",
  counter: [
    {
      rule: "covered_period",
      site: "avbase",
      url: "https://example.com/p",
      listed_count: 4,
      neighbors: ["ABC-122"],
    },
  ],
  triggered_by: { kind: "scrape", task_id: 9, rule_change_ids: ["R1"], operator: "ui" },
  ...patch,
});

const requested: URL[] = [];

function serve(body: unknown) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      requested.push(new URL(input instanceof Request ? input.url : String(input)));
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const show = (ui: React.ReactNode, at = "/page") =>
  renderAt(at, <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>);

// Select / EnumToggle 用到, jsdom 没有.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

describe("演员表改动记录", () => {
  beforeAll(async () => {
    await i18n.changeLanguage("zh-CN");
  });

  beforeEach(() => {
    document.body.innerHTML = "";
    requested.length = 0;
  });

  it("表里写明变动、原因、依据、触发与可信度", async () => {
    await show(<CastChangesTable items={[change()]} showFilm />);
    for (const text of ["− 删出", "有反证", "有反证：架空说明", "反证 1", "任务 #9", "补记推断"]) {
      expect(screen.getByText(text)).toBeTruthy();
    }
    expect(screen.getByText("规则: R1")).toBeTruthy();
    fireEvent.click(screen.getByText("反证 1"));
    await waitFor(() => expect(screen.getByText("相邻番号: ABC-122")).toBeTruthy());
  });

  it("演员页没有记录时不显示卡片", async () => {
    serve({ items: [], total: 0, page: 1, page_size: 50 });
    await show(<ActorCastChanges actorId={7} />);
    await waitFor(() => expect(requested.length).toBe(1));
    expect(screen.queryByText(/作品表改动/)).toBeNull();
  });

  it("演员页有记录时给出条数", async () => {
    serve({ items: [change()], total: 1, page: 1, page_size: 50 });
    await show(<ActorCastChanges actorId={7} />);
    await waitFor(() => expect(screen.getByText("作品表改动 (1)")).toBeTruthy());
  });

  it("总表按地址里的筛选请求接口, 空结果可清除筛选", async () => {
    serve({ items: [], total: 0, page: 1, page_size: 50 });
    await show(<CastChangesPanel />, "/page?unexplained=1&certainty=unknown");
    await waitFor(() => expect(requested.length).toBeGreaterThan(0));
    expect(requested[0]?.searchParams.get("unexplained_only")).toBe("true");
    expect(requested[0]?.searchParams.get("certainties")).toBe("unknown");
    await waitFor(() => expect(screen.getByText("清空筛选")).toBeTruthy());
  });

  it("共演待审的依据与历史可展开, 没有记录时什么都不显示", async () => {
    const item: CostarItem = {
      id: 1,
      metadata_id: 3,
      name: "架空甲",
      status: "adopted",
      updated_at: "2026-12-20T00:00:00Z",
      evidence: change(),
      history: [
        change({
          id: 2,
          track: "costar",
          change: "costar_status",
          reason: "costar_decided",
          reason_text: "",
          costar: { status_before: "pending", status_after: "adopted" },
        }),
      ],
    };
    await show(<CostarEvidence item={item} />);
    fireEvent.click(screen.getByText("历史 (1)"));
    await waitFor(() => expect(screen.getByText(/待审 → 已补入/)).toBeTruthy());

    document.body.innerHTML = "";
    await show(<CostarEvidence item={{ ...item, evidence: null, history: [] }} />);
    expect(screen.queryByText("依据")).toBeNull();
  });

  it("重算结果里写出采用后演员表的变动与原因", async () => {
    serve({
      metadata_id: 3,
      detail: {},
      cast_changes: [
        {
          change: "removed",
          person: "架空甲",
          reason: "page_counter",
          reason_text: "架空说明",
          basis: { counter: [{ site: "avbase", low: "2020-01-01", high: "2026-01-01" }] },
        },
      ],
    });
    await show(<ResultDetail metadataId={3} />);
    await waitFor(() => expect(screen.getByText("架空甲: 有反证")).toBeTruthy());
    expect(screen.getByText(/架空说明 · 反证 1: avbase 2020-01-01 ~ 2026-01-01/)).toBeTruthy();
  });
});
