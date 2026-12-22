import { Alert, Button, Group, Text } from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";

/** 分页内查询失败的提示与重试. */
export function QueryError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const { t } = useTranslation("cloud115");
  return (
    <Alert
      color={toneColor("danger")}
      variant="light"
      title={t("loadFailed")}
      icon={<IconAlertCircle size={16} />}
      style={{ flexShrink: 0 }}
    >
      <Group gap="sm" wrap="wrap">
        <Text size="sm">{extractErrorMessage(error, t("loadFailed"))}</Text>
        <Button size="xs" variant="default" onClick={onRetry}>
          {t("retry")}
        </Button>
      </Group>
    </Alert>
  );
}
