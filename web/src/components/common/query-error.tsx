// (fork) 读取失败的提示与重试: 分页、面板、弹窗里的查询共用.
import { Alert, Button, Group, Text } from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";

export function QueryError({
  error,
  onRetry,
  title,
}: {
  error: unknown;
  onRetry: () => void;
  /** 缺省「加载失败」. */
  title?: string;
}) {
  const { t } = useTranslation("common");
  const shown = title ?? t("status.error");
  return (
    <Alert
      color={toneColor("danger")}
      variant="light"
      title={shown}
      icon={<IconAlertCircle size={16} />}
      style={{ flexShrink: 0 }}
    >
      <Group gap="sm" wrap="wrap">
        <Text size="sm">{extractErrorMessage(error, shown)}</Text>
        <Button size="xs" variant="default" onClick={onRetry}>
          {t("actions.retry")}
        </Button>
      </Group>
    </Alert>
  );
}
