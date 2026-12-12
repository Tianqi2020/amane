import { Alert, Button, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  getSystemAlertsQueryKey,
  retryLoginCircuitMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SystemAlertResponse } from "@/client";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useSystemAlerts } from "@/hooks/use-system-alerts";

/**
 * 全局告警栏: 站点登录失效 (已熔断、刮削暂停) 与设置里用到的可选依赖缺失, 每页顶部显示.
 * 文案按告警的 code 本地化; 「重试」只是解除熔断, 之后的刮削重新发请求.
 */
export function SystemAlertsBanner() {
  const { t } = useTranslation("common");
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { data } = useSystemAlerts();
  const retry = useAppMutation({
    mutationOptions: retryLoginCircuitMutation(),
    invalidates: [getSystemAlertsQueryKey()],
    onSuccess: () => {
      notifications.show({
        color: "green",
        message: t("systemAlerts.retried"),
      });
      void queryClient.invalidateQueries({
        queryKey: getSystemAlertsQueryKey(),
      });
    },
  });

  const items = data?.items ?? [];
  if (items.length === 0) return null;
  return (
    <Stack gap="xs" mb="md">
      {items.map((alert) => (
        <Alert
          key={alert.key}
          color={alert.severity === "error" ? "red" : "yellow"}
          variant="filled"
          icon={<IconAlertTriangle size={18} />}
          title={
            alert.code === "site_login_lost"
              ? t("systemAlerts.siteLoginLost.title", { site: alert.params.site ?? "" })
              : t("systemAlerts.missingDependency.title", {
                  package: alert.params.package ?? "",
                  fix: alert.params.fix ?? "",
                })
          }
        >
          <Group gap="sm" justify="space-between" wrap="wrap">
            <Text size="sm">
              {alert.code === "site_login_lost"
                ? t("systemAlerts.siteLoginLost.body", { site: alert.params.site ?? "" })
                : t("systemAlerts.missingDependency.body", {
                    package: alert.params.package ?? "",
                    fix: alert.params.fix ?? "",
                  })}
            </Text>
            <AlertActions
              alert={alert}
              retrying={retry.isPending}
              onRetry={(site) => retry.mutate({ path: { site } })}
              onSettings={() =>
                void navigate({
                  to: "/settings",
                  search: { section: "scraping" },
                })
              }
            />
          </Group>
        </Alert>
      ))}
    </Stack>
  );
}

function AlertActions({
  alert,
  retrying,
  onRetry,
  onSettings,
}: {
  alert: SystemAlertResponse;
  retrying: boolean;
  onRetry: (site: string) => void;
  onSettings: () => void;
}) {
  const { t } = useTranslation("common");
  if (alert.code !== "site_login_lost") return null;
  return (
    <Group gap="xs">
      <Button
        size="xs"
        color="white"
        variant="white"
        c="red"
        loading={retrying}
        onClick={() => onRetry(alert.params.site ?? "")}
      >
        {t("systemAlerts.retry")}
      </Button>
      <Button size="xs" variant="outline" color="white" onClick={onSettings}>
        {t("systemAlerts.openSettings")}
      </Button>
    </Group>
  );
}
