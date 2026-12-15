import { Button, Checkbox, Group, List, Modal, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { DataUsageItem } from "@/client/types.gen";
import { useUsageLabels } from "@/hooks/use-usage-labels";
import { sumBytes } from "@/lib/data-usage";
import { formatFileSize } from "@/lib/utils";
import { toneColor } from "@/lib/ui-colors";

interface ClearConfirmModalProps {
  /** 将被清除的条目; 为空表示不显示. */
  items: DataUsageItem[];
  pending: boolean;
  onCancel: () => void;
  onConfirm: () => void;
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
    <Modal
      opened={items.length > 0}
      onClose={pending ? () => undefined : onCancel}
      title={t("confirm.title")}
      centered
      size="lg"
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
        <Group justify="flex-end">
          <Button variant="default" onClick={onCancel} disabled={pending}>
            {t("confirm.cancel")}
          </Button>
          <Button
            color={toneColor("danger")}
            loading={pending}
            disabled={lossy.length > 0 && !acknowledged}
            onClick={onConfirm}
          >
            {t("confirm.confirm")}
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
