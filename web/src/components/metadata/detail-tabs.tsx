// (fork) 影片详情下半部的页签: 收录 / 被收录 (合集识别, 有才出) / 播放与评论 / 文件与 115 / 来源与记录. 页签写进地址 (`tab`), 缺省是第一个.
import { Box, Tabs } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { lineageMovieOptions } from "@/client/@tanstack/react-query.gen";
import { CountBadge } from "@/components/common/count-badge";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { toneColor } from "@/lib/ui-colors";
import { useUrlEnum } from "@/lib/url-state";

export const FILM_TABS = ["sources", "containers", "watch", "files", "records"] as const;
type FilmTab = (typeof FILM_TABS)[number];

export function FilmDetailTabs({
  metadataId,
  playback,
  comments,
  fileCount,
  files,
  records,
  sources,
  sourcesLabel,
  sourceCount,
  containers,
  containersLabel,
  containerCount,
}: {
  metadataId: number;
  /** 这部片收录的影片; 不是合集为空. */
  sources: ReactNode;
  /** 页签叫法随种类变. */
  sourcesLabel: string;
  sourceCount: number;
  /** 收录了这部片的合集; 没有为空. */
  containers: ReactNode;
  containersLabel: string;
  containerCount: number;
  /** 播放与评论都没有时 (弃置且隐藏了评论) 不出第一个页签. */
  playback: ReactNode;
  comments: ReactNode;
  fileCount: number;
  files: ReactNode;
  records: ReactNode;
}) {
  const { t } = useTranslation("metadata");
  const hasWatch = playback != null || comments != null;
  const absent: Partial<Record<FilmTab, boolean>> = {
    sources: sources == null,
    containers: containers == null,
    watch: !hasWatch,
  };
  const tabs: readonly FilmTab[] = FILM_TABS.filter((item) => !absent[item]);
  const [tab, setTab] = useUrlEnum("tab", tabs, tabs[0]);
  // 来源有分歧要他选: 收在页签里看不见, 数字标在页签上.
  const { data: lineage } = useQuery({
    ...lineageMovieOptions({ path: { metadata_id: metadataId } }),
    retry: false,
  });
  const undecided = (lineage?.issues.length ?? 0) + (lineage?.disagreements.length ?? 0);
  const watchLabel =
    playback == null ? "watchComments" : comments == null ? "watchPlayback" : "watch";
  return (
    <Tabs
      value={tab}
      onChange={(value) => {
        const next = tabs.find((item) => item === value);
        if (next) setTab(next);
      }}
      // 换页签时正在放的视频与没发出的评论不能丢: 只藏起来, 不卸载也不停副作用.
      keepMounted
      keepMountedMode="display-none"
    >
      <ScrollTabsList mb="md">
        {sources != null && (
          <Tabs.Tab
            value="sources"
            rightSection={
              sourceCount > 0 ? <CountBadge count={sourceCount} color="gray" /> : undefined
            }
          >
            {sourcesLabel}
          </Tabs.Tab>
        )}
        {containers != null && (
          <Tabs.Tab
            value="containers"
            rightSection={<CountBadge count={containerCount} color="gray" />}
          >
            {containersLabel}
          </Tabs.Tab>
        )}
        {hasWatch && <Tabs.Tab value="watch">{t(`detailTabs.${watchLabel}`)}</Tabs.Tab>}
        <Tabs.Tab
          value="files"
          rightSection={fileCount > 0 ? <CountBadge count={fileCount} color="gray" /> : undefined}
        >
          {t("detailTabs.files")}
        </Tabs.Tab>
        <Tabs.Tab
          value="records"
          rightSection={
            undecided > 0 ? (
              <CountBadge count={undecided} color={toneColor("warning")} />
            ) : undefined
          }
        >
          {t("detailTabs.records")}
        </Tabs.Tab>
      </ScrollTabsList>
      {sources != null && <Tabs.Panel value="sources">{sources}</Tabs.Panel>}
      {containers != null && <Tabs.Panel value="containers">{containers}</Tabs.Panel>}
      {hasWatch && (
        <Tabs.Panel value="watch">
          <Panel>
            {playback}
            {comments}
          </Panel>
        </Tabs.Panel>
      )}
      <Tabs.Panel value="files">
        <Panel>{files}</Panel>
      </Tabs.Panel>
      <Tabs.Panel value="records">
        <Panel>{records}</Panel>
      </Tabs.Panel>
    </Tabs>
  );
}

/** 各块有的会不出内容, 用 flex 间距而不是逐块留边, 不出内容的不占空. */
function Panel({ children }: { children: ReactNode }) {
  return (
    <Box style={{ display: "flex", flexDirection: "column", gap: "var(--mantine-spacing-md)" }}>
      {children}
    </Box>
  );
}
