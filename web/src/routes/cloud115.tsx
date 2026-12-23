// (fork) 「115 网盘」: 概况 (登录、盘点、报告) / 来源 / 整理清单 / 原版核实 / 传输 / 文件 / 操作记录七个分页, 分页与筛选都进地址.
import { Stack, Tabs } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import type { CSSProperties } from "react";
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

const TABS = ["overview", "sources", "plan", "originals", "transfers", "files", "batches"] as const;

/** 来源、清单、原版核实与文件四页钉高, 表格在内部滚动、分页贴底; 概况与操作记录整块滚动. */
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
});

export const Route = createFileRoute("/cloud115")({
  validateSearch: cloud115SearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "overview" })] },
  component: Cloud115Page,
});

function Cloud115Page() {
  const { t } = useTranslation("cloud115");
  const [tab] = useUrlEnum("tab", TABS, "overview");
  const patchSearch = useSearchUpdater();
  useRefreshWhenDone();
  return (
    <Stack gap="md" style={{ height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" }}>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={<SettingsLink section="cloud115" label={t("settings")} />}
      />
      <Tabs
        value={tab}
        keepMounted={false}
        style={PANEL_STYLE}
        onChange={(value) => {
          const next = TABS.find((item) => item === value) ?? "overview";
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
            ...tabView("/cloud115", next), // 那个页签自己上次的筛选
          });
        }}
      >
        <ScrollTabsList>
          {TABS.map((item) => (
            <Tabs.Tab key={item} value={item}>
              {t(`tabs.${item}`)}
            </Tabs.Tab>
          ))}
        </ScrollTabsList>
        <Tabs.Panel value="overview" pt="md" style={SCROLL_PANEL_STYLE}>
          <Cloud115OverviewTab />
        </Tabs.Panel>
        <Tabs.Panel value="sources" pt="md" style={PANEL_STYLE}>
          <Cloud115SourcesTab />
        </Tabs.Panel>
        <Tabs.Panel value="plan" pt="md" style={PANEL_STYLE}>
          <Cloud115PlanTab />
        </Tabs.Panel>
        <Tabs.Panel value="originals" pt="md" style={SCROLL_PANEL_STYLE}>
          <Cloud115OriginalsTab />
        </Tabs.Panel>
        <Tabs.Panel value="transfers" pt="md" style={SCROLL_PANEL_STYLE}>
          <Cloud115TransfersTab />
        </Tabs.Panel>
        <Tabs.Panel value="files" pt="md" style={PANEL_STYLE}>
          <Cloud115FilesTab />
        </Tabs.Panel>
        <Tabs.Panel value="batches" pt="md" style={SCROLL_PANEL_STYLE}>
          <Cloud115BatchesTab />
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
