import { Alert, Button, Group, Text } from "@mantine/core";
import { IconRotateClockwise } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getRestartPendingOptions } from "@/client/@tanstack/react-query.gen";
import { useRestartServer } from "@/hooks/use-restart-server";
import { toneColor } from "@/lib/ui-colors";

/** 设置字段路径 → 设置页上的名字; 没登记名字 (如按站点的子项) 就显示路径. */
export function useRestartFieldLabel() {
  const { t } = useTranslation("settings");
  return (path: string) => t(`fields.${path}.label`, { defaultValue: path });
}

/**
 * (fork) 改了但要重启才生效的设置: 设置页顶部常驻提醒, 能从界面重启时给「现在重启」.
 * 保存后由设置页刷新本查询, 重启后后端的启动值更新, 提醒自然消失.
 */
export function RestartPendingBanner() {
  const { t } = useTranslation("settings");
  const label = useRestartFieldLabel();
  const pending = useQuery(getRestartPendingOptions());
  const restart = useRestartServer();
  const fields = pending.data?.fields ?? [];
  if (fields.length === 0) return null;
  const names = fields.map(label).join(t("restartPending.separator"));
  return (
    <Alert color={toneColor("warning")} variant="light" icon={<IconRotateClockwise size={18} />}>
      <Group justify="space-between" wrap="nowrap" gap="md">
        <Text size="sm">{t("restartPending.banner", { count: fields.length, names })}</Text>
        {pending.data?.can_restart ? (
          <Button
            style={{ flexShrink: 0 }}
            size="xs"
            color={toneColor("warning")}
            variant="light"
            loading={restart.isPending}
            onClick={() => restart.mutate(undefined)}
          >
            {t("restartPending.restartNow")}
          </Button>
        ) : (
          <Text size="xs" c="dimmed" style={{ flexShrink: 0 }}>
            {t("restartPending.manual")}
          </Text>
        )}
      </Group>
    </Alert>
  );
}
