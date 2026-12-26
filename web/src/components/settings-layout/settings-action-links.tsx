/**
 * 设置页分页顶部的「去执行」入口 (本 fork 自加): 开关在这里, 执行按钮在别的页, 这里给一条直达.
 * 反向 (功能页 -> 设置) 用 common/settings-link.tsx. 页 id 见 layout.ts.
 */
import { Group } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { ActionLink, type ActionTarget } from "@/components/common/action-link";

interface ActionEntry {
  target: ActionTarget;
  /** common:settingsLink.* 的键; 带 `ns` 时是那个命名空间里的完整键. */
  labelKey: string;
  ns?: "cloud115" | "transcode";
  /** 文案里 {{place}} 的键 (common:settingsLink.*). */
  placeKey?: string;
}

/** 用到的外部程序 (WinRAR、浏览器后端、Ollama、claude) 的位置与更新都在「依赖项」页. */
const TO_DEPENDENCIES: ActionEntry = {
  target: { to: "/settings", section: "dependencies" },
  labelKey: "toDependencies",
};

/** 登录、密钥与密码集中在「账号与密钥」页 (`block` 为那里的块锚点). */
const toAccount = (block?: string): ActionEntry => ({
  target: { to: "/settings", section: "accounts", block },
  labelKey: "toAccounts",
});

/** 整页的入口 (页 id). */
const PAGE_ACTIONS: Record<string, readonly ActionEntry[]> = {
  data: [
    { target: { to: "/data", tab: "usage" }, labelKey: "dataPage" },
    { target: { to: "/data", tab: "logs" }, labelKey: "toLogs" },
  ],
  cleanup: [{ target: { to: "/data", tab: "trash" }, labelKey: "toTrash" }, TO_DEPENDENCIES],
  sites: [toAccount(), TO_DEPENDENCIES],
  media_server: [toAccount("mediaAccount")],
  cloud115: [
    toAccount("cloud115Account"),
    { target: { to: "/cloud115" }, labelKey: "openPage", ns: "cloud115" },
  ],
  transcode: [{ target: { to: "/transcode" }, labelKey: "toTranscode" }, TO_DEPENDENCIES],
  // 声纹的设置在「转码」页
  compilation: [
    {
      target: { to: "/settings", section: "transcode", block: "compilationSound" },
      labelKey: "soundSettingsLink",
      ns: "transcode",
    },
  ],
  llm: [toAccount("llmAccount"), TO_DEPENDENCIES],
  ruling: [toAccount("rulingAccount"), TO_DEPENDENCIES],
};

/** 挂在某个块上的入口 (块锚点, 即该块的 title 或 section 名; 合并页里各块各自带自己的入口). */
const BLOCK_ACTIONS: Record<string, readonly ActionEntry[]> = {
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
  discard: [
    toAccount("discardPasswords"),
    { target: { to: "/data", tab: "usage" }, labelKey: "discardMovieNfoAt" },
  ],
  forum: [toAccount("forumAccount"), { target: { to: "/forum-links" }, labelKey: "toDownloads" }],
  actorProfile: [toAccount("dmmAccount")],
  agent: [toAccount("agentAccount")],
  r18: [toAccount("r18Account")],
};

export function SettingsActionLinks({
  pageId,
  blockAnchor,
}: {
  pageId?: string;
  blockAnchor?: string;
}) {
  const { t } = useTranslation(["common", "cloud115", "transcode"]);
  const entries = pageId ? PAGE_ACTIONS[pageId] : blockAnchor ? BLOCK_ACTIONS[blockAnchor] : null;
  if (!entries) return null;
  return (
    <Group
      gap="xs"
      mb={blockAnchor ? "md" : undefined}
      data-settings-actions={pageId ?? blockAnchor}
    >
      {entries.map((entry) => {
        const key = (k: string) => t(`settingsLink.${k}` as never);
        const label = entry.ns
          ? t(`${entry.ns}:${entry.labelKey}` as never)
          : entry.placeKey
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
