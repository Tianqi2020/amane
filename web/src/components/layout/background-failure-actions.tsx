import { Button, Group, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  dismissBackgroundAlertMutation,
  getSystemAlertsQueryKey,
  retryStartupStepMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SystemAlertResponse } from "@/client";
import { useAppMutation } from "@/hooks/use-app-mutation";

/** (fork) 后台出错告警的按钮: 「知道了」撤掉这一条; 合并告警可点开看明细. */
export function BackgroundFailureActions({ alert }: { alert: SystemAlertResponse }) {
  const { t } = useTranslation("common");
  const [open, setOpen] = useState(false);
  const dismiss = useAppMutation({ mutationOptions: dismissBackgroundAlertMutation() });
  const retryStep = useAppMutation({
    mutationOptions: retryStartupStepMutation(),
    invalidates: [getSystemAlertsQueryKey()],
  });
  const step = alert.params.retry;
  const details = alert.params.details;
  return (
    <Stack gap={4}>
      <Group gap="xs">
        {step ? (
          <Button
            size="xs"
            variant="white"
            color="white"
            c={alert.severity === "error" ? "red" : "yellow.9"}
            loading={retryStep.isPending}
            onClick={() => retryStep.mutate({ path: { key: step } })}
          >
            {t("systemAlerts.backgroundFailure.retry")}
          </Button>
        ) : null}
        {details ? (
          <Button size="xs" variant="outline" color="white" onClick={() => setOpen(!open)}>
            {t(
              open
                ? "systemAlerts.backgroundFailure.hideDetails"
                : "systemAlerts.backgroundFailure.showDetails",
            )}
          </Button>
        ) : null}
        <Button
          size="xs"
          variant="outline"
          color="white"
          loading={dismiss.isPending}
          onClick={() => dismiss.mutate({ body: { key: alert.key } })}
        >
          {t("systemAlerts.backgroundFailure.dismiss")}
        </Button>
      </Group>
      {open && details ? (
        <Text size="xs" mah={200} style={{ overflow: "auto", whiteSpace: "pre-wrap" }}>
          {details}
        </Text>
      ) : null}
    </Stack>
  );
}
