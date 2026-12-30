// (fork) 媒体库「清理」: 清理失效记录 / 清理无效文件与残留目录, 一个弹窗两个页签.
// 整理后的旧文件与旧图片回收站在 数据 › 回收站, 这里留一条带着本库的直达.
import { Button, Stack, Tabs, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconExternalLink } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { submitTaskMutation } from "@/client/@tanstack/react-query.gen";
import type { LibraryResponse } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { CleanupPanel } from "@/components/library/cleanup-panel";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

const TABS = ["records", "files"] as const;
type CleanupTab = (typeof TABS)[number];

/** 清理失效记录: 删除磁盘上已不存在的文件记录 (原扫描菜单里的「清理失效记录」, 动作不变, 先确认). */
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
  const ask = () => {
    void confirm({
      title: t("scan.modes.remove.label"),
      message: t("cleanupDialog.removeConfirm", { name: library.name }),
      confirmLabel: t("scan.modes.remove.label"),
    }).then((ok) => {
      if (ok) mutation.mutate({ body: { type: "refresh", library_id: library.id, scan: ["remove"] } });
    });
  };
  return (
    <Stack gap="sm" align="flex-start">
      <Text size="sm" c="dimmed">
        {t("scan.modes.remove.desc")}
      </Text>
      <Button
        variant="light"
        loading={mutation.isPending}
        onClick={ask}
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
  const navigate = useNavigate();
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
        </Tabs.List>
        <Tabs.Panel value="records">
          <InvalidRecordsTab library={library} />
        </Tabs.Panel>
        <Tabs.Panel value="files">
          <CleanupPanel library={library} opened={opened} onClose={onClose} embedded />
        </Tabs.Panel>
      </Tabs>
      <Button
        mt="md"
        size="compact-sm"
        variant="light"
        leftSection={<IconExternalLink size={14} />}
        onClick={() => {
          onClose();
          void navigate({ to: "/data", search: { tab: "trash", library: library.id } });
        }}
      >
        {t("cleanupDialog.toTrash")}
      </Button>
    </FormModal>
  );
}
