// (fork) Q442: 出错要说出来; 后端代号要译成文字.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Notifications } from "@mantine/notifications";
import { MantineProvider } from "@mantine/core";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { useFilmSelection } from "@/hooks/use-film-selection";
import { SeriesShelfRows } from "@/components/library-shelf/series-shelf-rows";
import { RecomputePanel, ResultDetail } from "@/components/lineage/recompute-panel";
import { NameZhCard } from "@/components/localized-names/name-zh-card";
import { RootsSidebar } from "@/components/path-picker/roots-sidebar";
import { AffectedFilmsCard } from "@/components/provenance/affected-films-card";
import { ProxyExitStatusCard } from "@/components/proxy-exits/proxy-exit-status-card";
import { SchedulesPage } from "@/components/schedule/schedules-page";
import { SeriesAlertsTab } from "@/components/series/series-alerts-tab";
import { SeriesSubscriptionsTab } from "@/components/series/series-subscriptions-tab";
import { SeriesWorksSection } from "@/components/series/series-works-section";
import { ActorIdentityPanel } from "@/components/media/actor-identity-panel";
import { FanartLightbox } from "@/components/media/fanart-lightbox";
import { verdictColor } from "@/components/metadata/lineage-labels";
import { OutputsPanel } from "@/components/metadata/outputs-panel";
import { PinnedUrlsPanel } from "@/components/metadata/pinned-urls-panel";
import i18n from "@/i18n";
import { forumFailureLabel, javlibraryFailureLabel } from "@/lib/javlibrary-failure";
import { toneColor } from "@/lib/ui-colors";
import { renderAt } from "./route-harness";

// jsdom 没有 ResizeObserver 和元素滚动, 分段控件与滚动区要用.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollTo ??= () => {};

/** ``broken`` 命中的路径回 500, 其余回 ``body``. */
function serve(broken: RegExp, body: (path: string) => unknown) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const url = new URL(input instanceof Request ? input.url : String(input));
      const failed = broken.test(url.pathname);
      return new Response(JSON.stringify(failed ? { detail: "boom" } : body(url.pathname)), {
        status: failed ? 500 : 200,
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });

const show = (node: ReactNode) =>
  renderAt(
    "/page",
    <QueryClientProvider client={client()}>
      {node}
      <Notifications />
    </QueryClientProvider>,
  );

beforeEach(async () => {
  document.body.innerHTML = "";
  await i18n.changeLanguage("zh-CN");
});

afterEach(cleanup);

describe("读取失败时给出错误和重试, 不整块消失", () => {
  it.each([
    { name: "已写到 NAS", node: <OutputsPanel metadataId={1} /> },
    { name: "指定网址", node: <PinnedUrlsPanel metadataId={1} /> },
    { name: "身份核对", node: <ActorIdentityPanel actorId={1} /> },
  ])("$name", async ({ node }) => {
    serve(/./, () => ({}));
    await show(node);
    expect(await screen.findByText("boom")).toBeTruthy();
    expect(screen.getByRole("button", { name: i18n.t("common:actions.retry") })).toBeTruthy();
  });

  it("采信名单读不到时不给「采信该站」", async () => {
    const record = {
      site: "wikipedia",
      status: "unused",
      source_url: null,
      evidence: "none",
      common_films: 0,
      listed_films: 0,
      reason: "说明",
      detail: {},
      assessed_at: "2026-01-01T00:00:00Z",
    };
    serve(/trusted/, () => ({ records: [record], reviews: [] }));
    await show(<ActorIdentityPanel actorId={1} />);
    expect(await screen.findByText("boom")).toBeTruthy();
    expect(screen.queryByText(i18n.t("metadata:actors.identity.trust"))).toBeNull();
  });
});

const SHELF_ROW = {
  id: 1,
  name: "系列甲",
  count: 3,
  is_favorite: false,
  owned_works: null,
  total_works: null,
  studio: null,
};

function ShelfRows() {
  const selection = useFilmSelection("scope");
  return (
    <SeriesShelfRows
      rows={[SHELF_ROW as never]} // 只给行里用到的字段
      loading={false}
      emptyMessage="空"
      edge={{ enabled: false, seconds: 3 }}
      selection={selection}
    />
  );
}

describe("出错不当成「没有数据」", () => {
  it.each([
    { name: "系列行", node: <ShelfRows />, empty: null },
    { name: "重算运行记录", node: <RecomputePanel />, empty: "lineage:recompute.noRuns" },
    { name: "重算明细", node: <ResultDetail metadataId={1} />, empty: null },
    { name: "中文名覆盖率", node: <NameZhCard />, empty: null },
    { name: "代理出口", node: <ProxyExitStatusCard />, empty: "settings:proxyExits.status.empty" },
    { name: "定时任务", node: <SchedulesPage />, empty: "schedules:empty" },
    { name: "新片", node: <SeriesAlertsTab />, empty: "seriesGaps:alerts.empty" },
    { name: "订阅清单", node: <SeriesSubscriptionsTab />, empty: "seriesGaps:subscriptions.empty" },
    {
      name: "系列作品清单",
      node: <SeriesWorksSection catalogId={1} />,
      empty: "seriesGaps:section.noCatalog",
    },
    { name: "盘符", node: <RootsSidebar currentPath="/" onNavigate={() => {}} />, empty: null },
    { name: "受影响的片", node: <AffectedFilmsCard />, empty: null },
  ])("$name", async ({ node, empty }) => {
    serve(/./, () => ({}));
    await show(node);
    expect((await screen.findAllByText("boom")).length).toBeGreaterThan(0);
    expect(
      screen.getAllByRole("button", { name: i18n.t("common:actions.retry") }).length,
    ).toBeGreaterThan(0);
    if (empty !== null) expect(screen.queryByText(t(empty))).toBeNull();
  });

  it("重算结果读不到时不显示「没有符合条件的结果」", async () => {
    const run = { run_id: "r1", scope: "all", state: "done", created_at: "2026-01-01T00:00:00Z" };
    serve(/results/, () => ({ items: [run] }));
    await show(<RecomputePanel />);
    expect(await screen.findByText("boom")).toBeTruthy();
    expect(screen.queryByText(t("lineage:recompute.noResults"))).toBeNull();
  });
});

describe("看图层", () => {
  it("大图加载失败显示「未找到图片」", async () => {
    render(<FanartLightbox images={["/a.jpg"]} initialIndex={0} onClose={() => {}} />, {
      wrapper: MantineProvider,
    });
    // 图片排队取到地址后才会换上带 src 的元素.
    await waitFor(() => expect(screen.getByRole("img").getAttribute("src")).toBe("/a.jpg"));
    fireEvent.error(screen.getByRole("img"));
    await waitFor(() => expect(screen.getByText(i18n.t("common:imageNotFound"))).toBeTruthy());
  });
});

/** 与界面同样的取文案方式. 键是拼出来的, 强类型的键集合接不住. */
const t = (key: string, options?: Record<string, unknown>) =>
  String(i18n.t(key as never, options as never));

describe("后端代号译成文字", () => {
  it("判定颜色: 没采用的不和「采用」同色", () => {
    expect(verdictColor("accepted")).toBe(toneColor("success"));
    for (const verdict of ["failed", "skipped", "stale", "missing"]) {
      expect(verdictColor(verdict)).not.toBe(toneColor("success"));
    }
  });

  it("论坛失败类别", () => {
    expect(forumFailureLabel(t, "unexpected_error")).toBe("意外错误, 详见日志");
    expect(forumFailureLabel(t, "timeout")).toBe(javlibraryFailureLabel(t, "timeout"));
    expect(forumFailureLabel(t, "brand_new_code")).toBe("brand_new_code");
  });
});

describe("演员身份核对读取失败 (Q442)", () => {
  it("演员页 (Q442): 出错时说明原因, 点重试能读回来", async () => {
    serve(/./, () => ({}));
    await show(<ActorIdentityPanel actorId={1} />);
    const retries = await screen.findAllByRole("button", { name: i18n.t("common:actions.retry") });
    serve(/$^/, () => ({ records: [], reviews: [], sites: [] }));
    for (const retry of retries) fireEvent.click(retry);
    await waitFor(() => {
      // 身份读回来之后, 采信名单那条的出错提示才露出来, 也点一下.
      for (const retry of screen.queryAllByRole("button", { name: i18n.t("common:actions.retry") }))
        fireEvent.click(retry);
      expect(screen.queryByText("boom")).toBeNull();
    });
  });
});
