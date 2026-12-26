import { Checkbox, List, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { DataUsageItem } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { BackupClearNote } from "@/components/data-usage/backup-details"; // (fork)
import { useUsageLabels } from "@/hooks/use-usage-labels";
import { sumBytes } from "@/lib/data-usage";
import { formatFileSize } from "@/lib/utils";
import { toneColor } from "@/lib/ui-colors";

interface ClearConfirmModalProps {
  /** 将被清除的条目; 为空表示不显示. */
  items: DataUsageItem[];
  pending: boolean;
  onCancel: () => void;
  /** 参数是确认框里「不能恢复」勾选框的状态 (没有 lossy 条目时不显示勾选框, 为 false). */
  onConfirm: (confirmLossy: boolean) => void;
}

/** 清除前的二次确认: 列出条目与合计, 会丢数据的另列红字, 并要求勾选「不能恢复」才可确认. */
export function ClearConfirmModal({ items, pending, onCancel, onConfirm }: ClearConfirmModalProps) {
  const { t } = useTranslation("dataUsage");
  const labels = useUsageLabels();
  const [acknowledged, setAcknowledged] = useState(false);
  const lossy = items.filter((item) => item.level === "lossy");
  const others = items.filter((item) => item.level !== "lossy");
  const hasRedownload = items.some((item) => item.level === "redownload");

  function describe(item: DataUsageItem): string {
    return `${labels.typeName(item.type)} · ${labels.locationName(item)} · ${formatFileSize(item.size_bytes)}`;
  }

  return (
    <FormModal
      opened={items.length > 0}
      onClose={onCancel}
      title={t("confirm.title")}
      size="simple"
      stickyFooter={false}
      submitting={pending}
      submitDisabled={lossy.length > 0 && !acknowledged}
      submitColor={toneColor("danger")}
      submitLabel={t("confirm.confirm")}
      cancelLabel={t("confirm.cancel")}
      onSubmit={() => onConfirm(lossy.length > 0 && acknowledged)}
      // 关闭后复位勾选: 下一次打开必须重新确认.
      onExitTransitionEnd={() => setAcknowledged(false)}
    >
      <Stack gap="md">
        <Text size="sm">
          {t("confirm.body", { value: items.length, size: formatFileSize(sumBytes(items)) })}
        </Text>
        {others.length > 0 ? (
          <List size="sm" spacing={2}>
            {others.map((item) => (
              <List.Item key={item.key}>{describe(item)}</List.Item>
            ))}
          </List>
        ) : null}
        {items.some((item) => item.type === "database_backup") ? <BackupClearNote /> : null}
        {hasRedownload ? (
          <Text size="xs" c="dimmed">
            {t("confirm.redownloadNote")}
          </Text>
        ) : null}
        {lossy.length > 0 ? (
          <Stack gap={4}>
            <Text size="sm" c={toneColor("danger")} fw={600}>
              {t("confirm.lossyTitle")}
            </Text>
            <List size="sm" spacing={2} c={toneColor("danger")}>
              {lossy.map((item) => (
                <List.Item key={item.key}>{describe(item)}</List.Item>
              ))}
            </List>
            <Checkbox
              mt="xs"
              color={toneColor("danger")}
              label={t("confirm.acknowledge")}
              checked={acknowledged}
              onChange={(event) => setAcknowledged(event.currentTarget.checked)}
            />
          </Stack>
        ) : null}
      </Stack>
    </FormModal>
  );
}
