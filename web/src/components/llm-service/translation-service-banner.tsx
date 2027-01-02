import { Alert, Button, Group, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle, IconPlayerPlay } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  getLlmServiceLogQueryKey,
  getLlmServiceStatusQueryKey,
  startLlmServiceMutation,
} from "@/client/@tanstack/react-query.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useLlmServiceStatus } from "@/hooks/use-llm-service";
import { notificationColor, toneColor } from "@/lib/ui-colors";

/**
 * 全局提示: 翻译会发请求、服务在本机且交给 Amane 管理, 但服务没在运行时, 每一页顶部都显示.
 * 「启动」只是调启动接口 (命令来自设置); 从不自动拉起.
 */
export function TranslationServiceBanner() {
  const { t } = useTranslation("common");
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { data } = useLlmServiceStatus();
  const start = useAppMutation({
    mutationOptions: startLlmServiceMutation(),
    invalidates: [getLlmServiceStatusQueryKey(), getLlmServiceLogQueryKey()],
    onSuccess: (result) => {
      if (!result.ok) {
        notifications.show({
          color: notificationColor("error"),
          title: t("translationService.startFailed"),
          message: result.message,
        });
      }
      queryClient.setQueryData(getLlmServiceStatusQueryKey(), result.status);
    },
  });

  if (!data?.warn_not_running) return null;
  return (
    <Alert
      color={toneColor("danger")}
      variant="filled"
      mb="md"
      icon={<IconAlertTriangle size={18} />}
      title={t("translationService.title")}
    >
      <Group gap="sm" justify="space-between" wrap="wrap">
        <Text size="sm">{t("translationService.body")}</Text>
        <Group gap="xs">
          <Button
            size="xs"
            color="white"
            variant="white"
            c={toneColor("danger")}
            leftSection={<IconPlayerPlay size={14} />}
            loading={start.isPending || data.busy != null}
            onClick={() => start.mutate({})}
          >
            {t("translationService.start")}
          </Button>
          <Button
            size="xs"
            variant="outline"
            color="white"
            onClick={() => void navigate({ to: "/settings", search: { section: "dependencies" } })}
          >
            {t("translationService.details")}
          </Button>
        </Group>
      </Group>
    </Alert>
  );
}
