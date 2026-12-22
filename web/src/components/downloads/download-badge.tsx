import { Badge } from "@mantine/core";
import { IconBan, IconClock, IconLink, IconRefresh, IconSearchOff } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { toneColor, type StatusTone } from "@/lib/ui-colors";
import type { DownloadBadgeKind } from "./download-state";

const BADGE_TONE: Record<DownloadBadgeKind, StatusTone> = {
  pending: "progress",
  has_links: "success",
  not_found: "warning",
  discarded: "danger",
  redownload: "progress",
};

const BADGE_ICON: Record<DownloadBadgeKind, ReactNode> = {
  pending: <IconClock size={12} />,
  has_links: <IconLink size={12} />,
  not_found: <IconSearchOff size={12} />,
  discarded: <IconBan size={12} />,
  redownload: <IconRefresh size={12} />,
};

/**
 * 下载状态角标: 待下载 / 有链接 / 没找到 / 弃置 / 重下. 有链接的点一下跳到链接清单并筛选这个番号.
 */
export function DownloadBadge({
  kind,
  number,
  hasLinks = false,
}: {
  kind: DownloadBadgeKind;
  /** 点「有链接」时筛选的番号. */
  number: string;
  /** 重下已经抽到链接时也能点进链接清单. */
  hasLinks?: boolean;
}) {
  const { t } = useTranslation("forum");
  const navigate = useNavigate();
  const clickable = kind === "has_links" || hasLinks;
  return (
    <Badge
      size="sm"
      variant="filled"
      color={toneColor(BADGE_TONE[kind])}
      autoContrast
      leftSection={BADGE_ICON[kind]}
      data-testid={`download-badge-${kind}`}
      style={clickable ? { cursor: "pointer" } : undefined}
      onClick={
        clickable
          ? () =>
              void navigate({
                to: "/forum-links",
                search: { tab: "links", number },
                state: { lastView: "arrive" },
              })
          : undefined
      }
    >
      {t(`download.badge.${kind}`)}
    </Badge>
  );
}
