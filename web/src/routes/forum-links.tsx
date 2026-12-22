import { Stack, Tabs } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import type { CSSProperties } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { PageHeader } from "@/components/common/page-header";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { ForumDownloadsTab } from "@/components/forum/forum-downloads-tab";
import { ForumLinksTab } from "@/components/forum/forum-links-tab";
import { ForumTrackingTab } from "@/components/forum/forum-tracking-tab";
import { JavlibrarySyncPanel } from "@/components/javlibrary-sync/javlibrary-sync-panel";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import { tabView } from "@/lib/last-view";
import { useSearchUpdater, useUrlEnum } from "@/lib/url-state";

const PANEL_STYLE: CSSProperties = {
  flex: 1,
  minHeight: 0,
  display: "flex",
  flexDirection: "column",
};

/** JavLibrary 同步的分页较长, 又没有自己的滚动表, 整个分页滚动. */
const SCROLL_PANEL_STYLE: CSSProperties = { flex: 1, minHeight: 0, overflowY: "auto" };

const TABS = ["links", "downloads", "tracking", "javlibrary"] as const;

const forumLinksSearchSchema = z.object({
  tab: z.enum(TABS).catch("links").default("links"),
  /** 当前标签页的页码 (第 1 页不写进地址). */
  page: z.coerce.number().int().min(1).optional().catch(undefined),
  /** 追踪列表的表头排序 (字段与方向); 默认顺序不写进地址. */
  sort: z.string().optional().catch(undefined),
  order: z.enum(["asc", "desc"]).optional().catch(undefined),
  /** 链接清单的番号筛选. 纯数字番号会被默认解析器读成数字, 一并收下. */
  number: z.union([z.string(), z.number()]).transform(String).optional().catch(undefined),
  /** 链接清单的来源多选, 逗号分隔. */
  sources: z.string().optional().catch(undefined),
});

export const Route = createFileRoute("/forum-links")({
  validateSearch: forumLinksSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "links" })] },
  component: ForumLinksPage,
});

function ForumLinksPage() {
  const { t } = useTranslation("forum");
  const [tab] = useUrlEnum("tab", TABS, "links");
  const patchSearch = useSearchUpdater();
  return (
    <Stack gap="md" style={{ height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" }}>
      <PageHeader title={t("links.title")} description={t("links.description")} />
      <Tabs
        value={tab}
        style={{
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
        onChange={(value) => {
          // 一次写入: 排序只属于追踪列表, 换分页时与页码一并清掉
          const next = TABS.find((item) => item === value) ?? "links";
          patchSearch({
            tab: next === "links" ? undefined : next,
            page: undefined,
            sort: undefined,
            order: undefined,
            number: undefined,
            sources: undefined,
            ...tabView("/forum-links", next), // 那个页签自己上次的筛选与排序
          });
        }}
      >
        <ScrollTabsList>
          {TABS.map((item) => (
            <Tabs.Tab key={item} value={item}>
              {t(`links.tabs.${item}`)}
            </Tabs.Tab>
          ))}
        </ScrollTabsList>
        <Tabs.Panel value="links" pt="md" style={PANEL_STYLE}>
          <ForumLinksTab />
        </Tabs.Panel>
        <Tabs.Panel value="downloads" pt="md" style={PANEL_STYLE}>
          <ForumDownloadsTab />
        </Tabs.Panel>
        <Tabs.Panel value="tracking" pt="md" style={PANEL_STYLE}>
          <ForumTrackingTab />
        </Tabs.Panel>
        <Tabs.Panel value="javlibrary" pt="md" style={SCROLL_PANEL_STYLE}>
          {tab === "javlibrary" && <JavlibrarySyncPanel />}
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
