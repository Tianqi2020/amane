import { Group, Menu, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  IconAdjustmentsHorizontal,
  IconCopy,
  IconDots,
  IconFileOff,
  IconFolderDown,
  IconPhotoX,
  IconScan,
  IconTrash,
} from "@tabler/icons-react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  deleteLibraryMutation,
  listLibrariesQueryKey,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import { listMedia, submitTask } from "@/client/sdk.gen";
import type { LibraryResponse } from "@/client/types.gen";
import { BroomIcon } from "@/components/common/broom-icon";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { CleanupPanel } from "@/components/library/cleanup-panel";
import { LegacyCleanupDialog } from "@/components/library/legacy-cleanup-dialog";
import { ImageTrashPanel } from "@/components/library/image-trash-panel";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { notificationColor } from "@/lib/ui-colors";

interface LibraryActionButtonsProps {
  library: LibraryResponse;
  onConfigure: () => void;
  onCopyConfig?: () => void;
  /** 删除成功后的额外动作 (详情页离开). 列表页不传. */
  onDeleted?: () => void;
  /** (fork) 不渲染扫描菜单 (窄屏由页面在标题区单独放 `LibraryScanMenu`). */
  hideScan?: boolean;
}

/**
 * 库级扫描菜单 (扫描新文件 / 刮削待处理文件 / 清理失效记录 / 补读视频信息).
 * (fork) 从 `LibraryActionButtons` 拆出, 窄屏作为页面主动作放在标题区, 不进筛选抽屉.
 */
export function LibraryScanMenu({ library }: { library: LibraryResponse }) {
  const { t } = useTranslation(["library", "common"]);

  const scanMutation = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => notifications.show({ message: t("common:toast.scanStarted"), color: "blue" }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  // (fork) 空 scan = 不扫描: 只按库内状态给待处理文件派刮削
  const scrapePendingMutation = useMutation({
    mutationFn: async () => {
      await submitTask({
        body: { type: "refresh", library_id: library.id, scan: [], scrape: ["pending"] },
        throwOnError: true,
      });
    },
    onSuccess: () =>
      notifications.show({
        message: t("common:toast.scrapeStarted"),
        color: notificationColor("submitted"),
      }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  /** (fork) 只刮库里还没刮的文件: REFRESH 不扫描 (scan 空集), 不重新遍历磁盘. 点之前确认并写明待刮件数. */
  async function handleScrapePending() {
    // 待处理件数: 取一条看 total (GET); 取不到时确认框不写数字.
    let pending: number | null = null;
    try {
      const { data } = await listMedia({
        query: { library_id: library.id, status: "pending", limit: 1 },
        throwOnError: true,
      });
      pending = data.total;
    } catch {
      pending = null;
    }
    if (pending === 0) {
      notifications.show({ message: t("scan.pendingNone"), color: notificationColor("info") });
      return;
    }
    const ok = await confirm({
      title: t("scan.modes.pending.label"),
      message:
        pending == null
          ? t("scan.pendingConfirmNoCount", { name: library.name })
          : t("scan.pendingConfirm", { name: library.name, num: pending }),
      confirmLabel: t("scan.modes.pending.label"),
      danger: false,
    });
    if (!ok) return;
    scrapePendingMutation.mutate();
  }

  return (
    <Menu shadow="md" position="bottom-end">
      <Menu.Target>
        <HintedActionIcon
          variant="light"
          loading={scanMutation.isPending || scrapePendingMutation.isPending}
          label={t("scan.menuLabel")}
        >
          <IconScan size={16} />
        </HintedActionIcon>
      </Menu.Target>
      <Menu.Dropdown maw="calc(100vw - 2rem)">
        <Menu.Label>{t("actionGroups.scan")}</Menu.Label>
        <Menu.Item
          onClick={() =>
            scanMutation.mutate({
              body: {
                type: "refresh",
                library_id: library.id,
                scan: ["add"],
                scrape: ["pending"],
              },
            })
          }
        >
          <Text size="sm">{t("scan.modes.add.label")}</Text>
          <Text size="xs" c="dimmed">
            {t("scan.modes.add.desc")}
          </Text>
        </Menu.Item>
        <Menu.Item onClick={() => void handleScrapePending()}>
          <Text size="sm">{t("scan.modes.pending.label")}</Text>
          <Text size="xs" c="dimmed">
            {t("scan.modes.pending.desc")}
          </Text>
        </Menu.Item>
        <Menu.Item
          onClick={() =>
            scanMutation.mutate({
              body: { type: "refresh", library_id: library.id, scan: ["remove"] },
            })
          }
        >
          <Text size="sm">{t("scan.modes.remove.label")}</Text>
          <Text size="xs" c="dimmed">
            {t("scan.modes.remove.desc")}
          </Text>
        </Menu.Item>
        <Menu.Item
          onClick={() =>
            scanMutation.mutate({
              body: { type: "video_info_backfill", library_id: library.id },
            })
          }
        >
          <Text size="sm">{t("scan.modes.probe.label")}</Text>
          <Text size="xs" c="dimmed">
            {t("scan.modes.probe.desc")}
          </Text>
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}

/** 列表卡片与详情表体顶栏共用. */
export function LibraryActionButtons({
  library,
  onConfigure,
  onCopyConfig,
  onDeleted,
  hideScan = false,
}: LibraryActionButtonsProps) {
  const { t } = useTranslation(["library", "common"]);
  const queryClient = useQueryClient();
  const [cleanupOpen, setCleanupOpen] = useState(false);
  const [imageTrashOpen, setImageTrashOpen] = useState(false);
  const [legacyOpen, setLegacyOpen] = useState(false);

  const invalidate = () =>
    void queryClient.invalidateQueries({ queryKey: listLibrariesQueryKey() });

  const organizeMutation = useMutation({
    mutationFn: async () => {
      await submitTask({
        body: { type: "organize", library_id: library.id },
        throwOnError: true,
      });
    },
    onSuccess: () =>
      notifications.show({ message: t("common:toast.organizeStarted"), color: "blue" }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const deleteMutation = useMutation({
    ...deleteLibraryMutation(),
    onSuccess: (data) => {
      notifications.show({ message: t("common:toast.watchPathRemoved"), color: "teal" });
      if (data.auto_organize_disabled.length > 0) {
        notifications.show({
          message: t("deleteLibrary.autoOrganizeDisabled", {
            names: data.auto_organize_disabled.join(", "),
          }),
          color: "yellow",
        });
      }
      if (data.series_check_disabled.length > 0) {
        notifications.show({
          message: t("deleteLibrary.seriesCheckDisabled", {
            names: data.series_check_disabled.join(", "),
          }),
          color: "yellow",
        });
      }
      invalidate();
      onDeleted?.();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  async function handleDelete() {
    const ok = await confirm({
      title: t("deleteLibrary.confirmTitle"),
      message: t("deleteLibrary.confirmDescEmpty", { name: library.name }),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    deleteMutation.mutate({ path: { library_id: library.id } });
  }

  return (
    <Group gap={4} wrap="nowrap">
      {!hideScan && <LibraryScanMenu library={library} />}
      {/* (fork) 原来平铺的 7 个图标按组收进一个菜单: 整理 / 清理与回收 / 媒体库设置 */}
      <Menu shadow="md" position="bottom-end">
        <Menu.Target>
          <HintedActionIcon
            variant="light"
            loading={organizeMutation.isPending || deleteMutation.isPending}
            label={t("actionGroups.menuLabel")}
          >
            <IconDots size={16} />
          </HintedActionIcon>
        </Menu.Target>
        <Menu.Dropdown maw="calc(100vw - 2rem)">
          <Menu.Label>{t("actionGroups.organize")}</Menu.Label>
          <Menu.Item
            leftSection={<IconFolderDown size={16} />}
            onClick={() => void organizeMutation.mutate()}
          >
            {t("organize.tooltip")}
          </Menu.Item>
          <Menu.Divider />
          <Menu.Label>{t("actionGroups.cleanup")}</Menu.Label>
          <Menu.Item leftSection={<BroomIcon size={16} />} onClick={() => setCleanupOpen(true)}>
            {t("cleanup.tooltip")}
          </Menu.Item>
          <Menu.Item leftSection={<IconFileOff size={16} />} onClick={() => setLegacyOpen(true)}>
            {t("legacyCleanup.tooltip")}
          </Menu.Item>
          <Menu.Item leftSection={<IconPhotoX size={16} />} onClick={() => setImageTrashOpen(true)}>
            {t("imageTrash.tooltip")}
          </Menu.Item>
          <Menu.Divider />
          <Menu.Label>{t("actionGroups.settings")}</Menu.Label>
          <Menu.Item leftSection={<IconAdjustmentsHorizontal size={16} />} onClick={onConfigure}>
            {t("configureLibrary")}
          </Menu.Item>
          {onCopyConfig && (
            <Menu.Item leftSection={<IconCopy size={16} />} onClick={onCopyConfig}>
              {t("common:actions.copyConfig")}
            </Menu.Item>
          )}
          <Menu.Item
            color="red"
            leftSection={<IconTrash size={16} />}
            onClick={() => void handleDelete()}
          >
            {t("deleteLibrary.tooltip")}
          </Menu.Item>
        </Menu.Dropdown>
      </Menu>
      <CleanupPanel library={library} opened={cleanupOpen} onClose={() => setCleanupOpen(false)} />
      <LegacyCleanupDialog
        library={library}
        opened={legacyOpen}
        onClose={() => setLegacyOpen(false)}
      />
      <ImageTrashPanel
        library={library}
        opened={imageTrashOpen}
        onClose={() => setImageTrashOpen(false)}
      />
    </Group>
  );
}
