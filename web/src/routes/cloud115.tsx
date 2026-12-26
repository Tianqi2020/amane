// (fork) 「115 网盘」: 概况 (登录状态、盘点、报告) / 整理 (来源、整理清单、操作记录) / 传输与打包 (传输、原版核实) / 文件.
// 地址里的 `tab` 是最里面那一层, 顶上的分页由它推出来; 筛选也进地址.
import { Box, Stack, Tabs } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import type { CSSProperties, ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { Cloud115BatchesTab } from "@/components/cloud115/batches-tab";
import { CLOUD115_FILE_STATES, Cloud115FilesTab } from "@/components/cloud115/files-tab";
import { Cloud115OriginalsTab } from "@/components/cloud115/originals-tab";
import { Cloud115OverviewTab } from "@/components/cloud115/overview-tab";
import { Cloud115PlanTab } from "@/components/cloud115/plan-tab";
import { CLOUD115_SOURCE_SHOWS, Cloud115SourcesTab } from "@/components/cloud115/sources-tab";
import { Cloud115TransfersTab } from "@/components/cloud115/transfers-tab";
import { useRefreshWhenDone } from "@/components/cloud115/use-cloud115";
import { EnumToggle } from "@/components/common/enum-toggle";
import { PageHeader } from "@/components/common/page-header";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { SettingsLink } from "@/components/common/settings-link";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import {
  CLOUD115_CATEGORIES,
  CLOUD115_JOB_STATUSES,
  CLOUD115_ORIGINAL_PROBLEMS,
  CLOUD115_ORIGINAL_STATUSES,
  CLOUD115_PLAN_VIEWS,
} from "@/lib/exhaustive-maps";
import { tabView } from "@/lib/last-view";
import { useSearchUpdater, useUrlEnum } from "@/lib/url-state";

const SECTIONS = [
  { key: "overview", tabs: ["overview"] },
  { key: "organize", tabs: ["sources", "plan", "batches"] },
  { key: "transfer", tabs: ["transfers", "originals"] },
  { key: "files", tabs: ["files"] },
] as const;
type Cloud115Tab = (typeof SECTIONS)[number]["tabs"][number];

const TABS = SECTIONS.flatMap((section): readonly Cloud115Tab[] => section.tabs);

/** 来源、清单与文件三页钉高, 表格在内部滚动、分页贴底; 其余整块滚动. */
const PANEL_STYLE: CSSProperties = {
  flex: 1,
  minHeight: 0,
  display: "flex",
  flexDirection: "column",
};
const SCROLL_PANEL_STYLE: CSSProperties = { flex: 1, minHeight: 0, overflow: "auto" };

const cloud115SearchSchema = z.object({
  tab: z.enum(TABS).catch("overview").default("overview"),
  page: z.coerce.number().int().min(1).optional().catch(undefined),
  /** 整理清单看哪一类. */
  view: z.enum(CLOUD115_PLAN_VIEWS).optional().catch(undefined),
  /** 文件页的筛选. 纯数字会被默认解析器读成数字, 一并收下. */
  q: z.union([z.string(), z.number()]).transform(String).optional().catch(undefined),
  category: z.enum(CLOUD115_CATEGORIES).optional().catch(undefined),
  state: z.enum(CLOUD115_FILE_STATES).optional().catch(undefined),
  /** 来源页看哪些文件夹, 在哪个文件夹里. */
  show: z.enum(CLOUD115_SOURCE_SHOWS).optional().catch(undefined),
  folder: z.union([z.string(), z.number()]).transform(String).optional().catch(undefined),
  /** 原版核实页的筛选. */
  status: z.enum(CLOUD115_ORIGINAL_STATUSES).optional().catch(undefined),
  problem: z.enum(CLOUD115_ORIGINAL_PROBLEMS).optional().catch(undefined),
  /** 传输页看哪种状态. */
  job: z.enum(CLOUD115_JOB_STATUSES).optional().catch(undefined),
  /** (fork) 表头排序; 各页签的字段不同, 换页签时清掉. */
  sort: z.string().optional().catch(undefined),
  order: z.enum(["asc", "desc"]).optional().catch(undefined),
});

export const Route = createFileRoute("/cloud115")({
  validateSearch: cloud115SearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "overview" })] },
  component: Cloud115Page,
});

const CONTENT = {
  overview: { style: SCROLL_PANEL_STYLE, render: () => <Cloud115OverviewTab /> },
  sources: { style: PANEL_STYLE, render: () => <Cloud115SourcesTab /> },
  plan: { style: PANEL_STYLE, render: () => <Cloud115PlanTab /> },
  batches: { style: SCROLL_PANEL_STYLE, render: () => <Cloud115BatchesTab /> },
  transfers: { style: SCROLL_PANEL_STYLE, render: () => <Cloud115TransfersTab /> },
  originals: { style: SCROLL_PANEL_STYLE, render: () => <Cloud115OriginalsTab /> },
  files: { style: PANEL_STYLE, render: () => <Cloud115FilesTab /> },
} as const satisfies Record<Cloud115Tab, { style: CSSProperties; render: () => ReactNode }>;

function Cloud115Page() {
  const { t } = useTranslation("cloud115");
  const [tab] = useUrlEnum("tab", TABS, "overview");
  const patchSearch = useSearchUpdater();
  useRefreshWhenDone();
  const section =
    SECTIONS.find((item) => item.tabs.some((candidate) => candidate === tab)) ?? SECTIONS[0];
  const inner: readonly Cloud115Tab[] = section.tabs;

  function open(next: Cloud115Tab) {
    // 筛选只属于各自的分页, 换分页时一并清掉
    patchSearch({
      tab: next === "overview" ? undefined : next,
      page: undefined,
      view: undefined,
      q: undefined,
      category: undefined,
      state: undefined,
      show: undefined,
      folder: undefined,
      status: undefined,
      problem: undefined,
      job: undefined,
      sort: undefined,
      order: undefined,
      ...tabView("/cloud115", next), // 那个页签自己上次的筛选
    });
  }

  return (
    <Stack gap="md" style={{ height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" }}>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={<SettingsLink section="cloud115" label={t("settings")} />}
      />
      <Tabs
        value={section.key}
        keepMounted={false}
        style={PANEL_STYLE}
        onChange={(value) => {
          const next = SECTIONS.find((item) => item.key === value);
          if (next) open(next.tabs[0]);
        }}
      >
        <ScrollTabsList>
          {SECTIONS.map((item) => (
            <Tabs.Tab key={item.key} value={item.key}>
              {t(`sections.${item.key}`)}
            </Tabs.Tab>
          ))}
        </ScrollTabsList>
        <Tabs.Panel value={section.key} pt="md" style={PANEL_STYLE}>
          {inner.length > 1 && (
            <Box pb="md" style={{ flexShrink: 0 }}>
              <EnumToggle
                options={inner}
                value={tab}
                getLabel={(item) => t(`tabs.${item}`)}
                onChange={open}
              />
            </Box>
          )}
          <Box key={tab} style={CONTENT[tab].style}>
            {CONTENT[tab].render()}
          </Box>
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
