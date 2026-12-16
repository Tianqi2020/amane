// (fork) 媒体库「清理」: 原来是菜单里四个独立项 (清理失效记录 / 清理无效文件与残留目录 / 清除整理后的旧文件 / 旧图片回收站),
// 合成一个弹窗四个页签. 各页签的内容与确认流程沿用原来的面板, 只是不再各自开一个弹窗.
import { Button, Stack, Tabs, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { submitTaskMutation } from "@/client/@tanstack/react-query.gen";
import type { LibraryResponse } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { CleanupPanel } from "@/components/library/cleanup-panel";
import { ImageTrashPanel } from "@/components/library/image-trash-panel";
import { LegacyCleanupDialog } from "@/components/library/legacy-cleanup-dialog";
import { extractErrorMessage } from "@/lib/api-error";

const TABS = ["records", "files", "legacy", "imageTrash"] as const;
type CleanupTab = (typeof TABS)[number];

/** 清理失效记录: 删除磁盘上已不存在的文件记录 (原扫描菜单里的「清理失效记录」, 动作不变, 没有确认步骤). */
function InvalidRecordsTab({ library }: { library: LibraryResponse }) {
  const { t } = useTranslation(["library", "common"]);
  const mutation = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => notifications.show({ message: t("common:toast.scanStarted"), color: "blue" }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  return (
    <Stack gap="sm" align="flex-start">
      <Text size="sm" c="dimmed">
        {t("scan.modes.remove.desc")}
      </Text>
      <Button
        variant="light"
        loading={mutation.isPending}
        onClick={() =>
          mutation.mutate({ body: { type: "refresh", library_id: library.id, scan: ["remove"] } })
        }
      >
        {t("scan.modes.remove.label")}
      </Button>
    </Stack>
  );
}

interface LibraryCleanupDialogProps {
  library: LibraryResponse;
  opened: boolean;
  onClose: () => void;
}

export function LibraryCleanupDialog({ library, opened, onClose }: LibraryCleanupDialogProps) {
  const { t } = useTranslation(["library", "common"]);
  const [tab, setTab] = useState<CleanupTab>("records");
  return (
    <FormModal
      opened={opened}
      onClose={onClose}
      title={t("cleanupDialog.title")}
      cancelLabel={t("common:actions.close")}
    >
      <Tabs
        value={tab}
        onChange={(v) => setTab(TABS.find((x) => x === v) ?? "records")}
        keepMounted={false}
      >
        <Tabs.List mb="sm" style={{ flexWrap: "nowrap", overflowX: "auto" }}>
          <Tabs.Tab value="records">{t("cleanupDialog.tabs.records")}</Tabs.Tab>
          <Tabs.Tab value="files">{t("cleanupDialog.tabs.files")}</Tabs.Tab>
          <Tabs.Tab value="legacy">{t("cleanupDialog.tabs.legacy")}</Tabs.Tab>
          <Tabs.Tab value="imageTrash">{t("cleanupDialog.tabs.imageTrash")}</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value="records">
          <InvalidRecordsTab library={library} />
        </Tabs.Panel>
        <Tabs.Panel value="files">
          <CleanupPanel library={library} opened={opened} onClose={onClose} embedded />
        </Tabs.Panel>
        <Tabs.Panel value="legacy">
          <LegacyCleanupDialog library={library} opened={opened} onClose={onClose} embedded />
        </Tabs.Panel>
        <Tabs.Panel value="imageTrash">
          <ImageTrashPanel library={library} opened={opened} onClose={onClose} embedded />
        </Tabs.Panel>
      </Tabs>
    </FormModal>
  );
}
