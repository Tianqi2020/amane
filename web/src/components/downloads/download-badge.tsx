import { Badge } from "@mantine/core";
import { IconBan, IconClock, IconLink, IconRefresh, IconSearchOff } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { toneColor, type StatusTone } from "@/lib/ui-colors";
import type { CoverMarkContents } from "@/components/cover-marks/cover-marks";
import type { CoverMarkId } from "@/lib/cover-marks/registry";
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

/** 跳到链接清单并筛选这个番号. */
function useOpenForumLinks() {
  const navigate = useNavigate();
  return (number: string) =>
    void navigate({
      to: "/forum-links",
      search: { tab: "links", number },
      state: { lastView: "arrive" },
    });
}

const COVER_MARK = {
  pending: "download_pending",
  has_links: "download_links",
  not_found: "download_not_found",
  discarded: "download_discarded",
  redownload: "download_again",
} as const satisfies Record<DownloadBadgeKind, CoverMarkId<"work">>;

/** 作品封面上的下载状态标记, 与 `DownloadBadge` 同义; 没有下载状态时为空. */
export function useDownloadMark(
  download: DownloadBadgeProps | null | undefined,
): CoverMarkContents<"work"> {
  const { t } = useTranslation("forum");
  const openLinks = useOpenForumLinks();
  if (!download) return {};
  const { kind, number, hasLinks = false } = download;
  return {
    [COVER_MARK[kind]]: {
      label: t(`download.badge.${kind}`),
      testId: `download-badge-${kind}`,
      onClick: kind === "has_links" || hasLinks ? () => openLinks(number) : undefined,
    },
  };
}

export interface DownloadBadgeProps {
  kind: DownloadBadgeKind;
  /** 点「有链接」时筛选的番号. */
  number: string;
  /** 重下已经抽到链接时也能点进链接清单. */
  hasLinks?: boolean;
}

/**
 * 下载状态角标: 待下载 / 有链接 / 没找到 / 弃置 / 重下. 有链接的点一下跳到链接清单并筛选这个番号.
 */
export function DownloadBadge({ kind, number, hasLinks = false }: DownloadBadgeProps) {
  const { t } = useTranslation("forum");
  const openLinks = useOpenForumLinks();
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
      onClick={clickable ? () => openLinks(number) : undefined}
    >
      {t(`download.badge.${kind}`)}
    </Badge>
  );
}
