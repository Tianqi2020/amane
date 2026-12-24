import { Alert, Text } from "@mantine/core";
import { IconPlayerPause } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getTaskWorkerOptions } from "@/client/@tanstack/react-query.gen";

/** (fork) 任务页顶部提示: 任务引擎是谁、什么时候暂停的. */
export function PausedBanner() {
  const { t, i18n } = useTranslation("tasks");
  const { data: worker } = useQuery(getTaskWorkerOptions());
  if (!worker?.paused || !worker.paused_at) return null;
  const time = new Date(worker.paused_at).toLocaleString(i18n.language);
  return (
    <Alert color="yellow" icon={<IconPlayerPause size={16} />} mb="sm">
      <Text size="sm">
        {t(worker.paused_by === "system" ? "worker.pausedBySystem" : "worker.pausedByUser", {
          time,
        })}
      </Text>
    </Alert>
  );
}
