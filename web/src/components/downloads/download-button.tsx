import { Button, Tooltip } from "@mantine/core";
import { IconPlaylistAdd, IconRefresh, IconX } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { DownloadActionKind } from "./download-state";
import { toneColor } from "@/lib/ui-colors";

/**
 * 加入下载 / 重新下载 / 取消下载 按钮 (系列作品卡、新片、影片详情共用).
 * 「加入」只把片放进下载列表 (同时写 JavLibrary「我想要」), 不触发搜索; 搜索在链接清单的「下载列表」里开始.
 */
export function DownloadButton({
  action,
  loading,
  onClick,
  size = "compact-xs",
}: {
  action: Exclude<DownloadActionKind, "none">;
  loading?: boolean;
  onClick: () => void;
  size?: "compact-xs" | "xs" | "sm";
}) {
  const { t } = useTranslation("forum");
  if (action === "archived" || action === "on_cloud") {
    // 置灰但保留悬停提示: 用 data-disabled 而不是 disabled (后者收不到鼠标事件)
    return (
      <Tooltip
        label={t(action === "archived" ? "download.archivedHint" : "download.onCloudHint")}
        multiline
        w={260}
      >
        <Button
          size={size}
          variant="light"
          data-disabled
          aria-disabled
          leftSection={<IconRefresh size={12} />}
          data-testid={`download-button-${action}`}
          onClick={(event) => event.preventDefault()}
        >
          {t(action === "archived" ? "download.action.redownload" : "download.action.add")}
        </Button>
      </Tooltip>
    );
  }
  const icon =
    action === "cancel" ? (
      <IconX size={12} />
    ) : action === "redownload" ? (
      <IconRefresh size={12} />
    ) : (
      <IconPlaylistAdd size={12} />
    );
  return (
    <Tooltip label={t(`download.writeHint.${action}`)} multiline w={260}>
      <Button
        size={size}
        variant="light"
        color={action === "cancel" ? toneColor("neutral") : undefined}
        leftSection={icon}
        loading={loading}
        data-testid={`download-button-${action}`}
        onClick={onClick}
      >
        {t(`download.action.${action}`)}
      </Button>
    </Tooltip>
  );
}
