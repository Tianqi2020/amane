// (fork) 「转码」: 队列 / 挑原档 / 替换片库. 分页与筛选进地址.
import { Stack, Tabs } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import type { CSSProperties, ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { PageHeader } from "@/components/common/page-header";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { SettingsLink } from "@/components/common/settings-link";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import {
  TRANSCODE_ORIGINAL_SHOWS,
  TranscodeOriginalsTab,
} from "@/components/transcode/originals-tab";
import { TranscodeQueueTab } from "@/components/transcode/queue-tab";
import { TRANSCODE_REPLACE_VIEWS, TranscodeReplaceTab } from "@/components/transcode/replace-tab";
import { TRANSCODE_STATUSES } from "@/lib/exhaustive-maps";
import { tabView } from "@/lib/last-view";
import { useSearchUpdater, useUrlEnum } from "@/lib/url-state";

const TABS = ["queue", "originals", "replace"] as const;
type TranscodeTab = (typeof TABS)[number];

const text = z.union([z.string(), z.number()]).transform(String).optional().catch(undefined);

const transcodeSearchSchema = z.object({
  tab: z.enum(TABS).catch("queue").default("queue"),
  page: z.coerce.number().int().min(1).optional().catch(undefined),
  /** 队列: 看哪种状态, 只看哪个番号. */
  status: z.enum(TRANSCODE_STATUSES).optional().catch(undefined),
  q: text,
  /** 挑原档: 看哪个位置 (缺省是取回影片的文件夹), 要不要连转过的一起列. */
  folder: text,
  show: z.enum(TRANSCODE_ORIGINAL_SHOWS).optional().catch(undefined),
  /** 替换片库: 还没换的, 或换好了还没传到 115 的. */
  view: z.enum(TRANSCODE_REPLACE_VIEWS).optional().catch(undefined),
  /** (fork) 表头排序; 各页签的字段不同, 换页签时清掉. */
  sort: z.string().optional().catch(undefined),
  order: z.enum(["asc", "desc"]).optional().catch(undefined),
});

export const Route = createFileRoute("/transcode")({
  validateSearch: transcodeSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "queue" })] },
  component: TranscodePage,
});

/** 三页都钉高, 表格在内部滚动、分页贴底; 队列上面的卡片可能很高, 整块滚动. */
const PANEL_STYLE: CSSProperties = {
  flex: 1,
  minHeight: 0,
  display: "flex",
  flexDirection: "column",
};
const SCROLL_PANEL_STYLE: CSSProperties = { flex: 1, minHeight: 0, overflow: "auto" };

const CONTENT = {
  queue: { style: SCROLL_PANEL_STYLE, render: () => <TranscodeQueueTab /> },
  originals: { style: PANEL_STYLE, render: () => <TranscodeOriginalsTab /> },
  replace: { style: PANEL_STYLE, render: () => <TranscodeReplaceTab /> },
} as const satisfies Record<TranscodeTab, { style: CSSProperties; render: () => ReactNode }>;

function TranscodePage() {
  const { t } = useTranslation("transcode");
  const [tab] = useUrlEnum("tab", TABS, "queue");
  const patchSearch = useSearchUpdater();
  return (
    <Stack gap="md" style={{ height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" }}>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={<SettingsLink section="transcode" label={t("settings")} />}
      />
      <Tabs
        value={tab}
        keepMounted={false}
        style={PANEL_STYLE}
        onChange={(value) => {
          const next = TABS.find((item) => item === value);
          // 筛选只属于各自的分页, 换分页时一并清掉
          if (next)
            patchSearch({
              tab: next === "queue" ? undefined : next,
              page: undefined,
              status: undefined,
              q: undefined,
              folder: undefined,
              show: undefined,
              view: undefined,
              sort: undefined,
              order: undefined,
              ...tabView("/transcode", next), // 那个页签自己上次的筛选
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
        <Tabs.Panel value={tab} pt="md" style={CONTENT[tab].style}>
          {CONTENT[tab].render()}
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
