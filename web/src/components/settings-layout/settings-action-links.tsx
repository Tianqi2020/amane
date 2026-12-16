/**
 * 设置页分页顶部的「去执行」入口 (本 fork 自加): 开关在这里, 执行按钮在别的页, 这里给一条直达.
 * 反向 (功能页 -> 设置) 用 common/settings-link.tsx. 页 id 见 layout.ts.
 */
import { Group } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { ActionLink, type ActionTarget } from "@/components/common/action-link";

interface ActionEntry {
  target: ActionTarget;
  /** common:settingsLink.* 的键. */
  labelKey: string;
  /** 文案里 {{place}} 的键 (common:settingsLink.*). */
  placeKey?: string;
}

const PAGE_ACTIONS: Record<string, readonly ActionEntry[]> = {
  facet_dedup: [
    {
      target: { to: "/catalog/$kind", kind: "studio" },
      labelKey: "dedupAt",
      placeKey: "studioPage",
    },
    {
      target: { to: "/catalog/$kind", kind: "tag" },
      labelKey: "dedupAt",
      placeKey: "tagPage",
    },
    { target: { to: "/actors" }, labelKey: "dedupAt", placeKey: "actorsPage" },
  ],
  facet_names: [
    {
      target: { to: "/catalog/$kind", kind: "studio" },
      labelKey: "namesAt",
      placeKey: "studioPage",
    },
    {
      target: { to: "/catalog/$kind", kind: "publisher" },
      labelKey: "namesAt",
      placeKey: "publisherPage",
    },
  ],
  unmask: [{ target: { to: "/nfo-reviews", tab: "unmask" }, labelKey: "unmaskReviews" }],
  data: [{ target: { to: "/system", tab: "data" }, labelKey: "dataPage" }],
  cleanup: [{ target: { to: "/system", tab: "data" }, labelKey: "dataPage" }],
  // (fork) 「给已弃置影片补写 movie.nfo」从设置页挪到任务页的「更多」菜单
  discard: [{ target: { to: "/tasks" }, labelKey: "discardMovieNfoAt" }],
  network: [{ target: { to: "/system", tab: "network" }, labelKey: "toNetwork" }],
};

export function SettingsActionLinks({ pageId }: { pageId: string }) {
  const { t } = useTranslation("common");
  const entries = PAGE_ACTIONS[pageId];
  if (!entries) return null;
  return (
    <Group gap="xs" data-settings-actions={pageId}>
      {entries.map((entry) => {
        const key = (k: string) => t(`settingsLink.${k}` as never);
        const label = entry.placeKey
          ? t(`settingsLink.${entry.labelKey}` as never, { place: key(entry.placeKey) })
          : key(entry.labelKey);
        return (
          <ActionLink
            key={`${entry.labelKey}:${entry.placeKey ?? ""}`}
            target={entry.target}
            label={label}
          />
        );
      })}
    </Group>
  );
}
