import { Alert, Text } from "@mantine/core";
import { IconPlayerPause } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getTaskResumeOptions, getTaskWorkerOptions } from "@/client/@tanstack/react-query.gen";

/** (fork) 任务页顶部提示: 任务引擎是谁、什么时候暂停的. */
export function PausedBanner() {
  const { t } = useTranslation("tasks");
  const { data: worker } = useQuery(getTaskWorkerOptions());
  const { data: resume } = useQuery(getTaskResumeOptions());
  // 恢复横幅在时它已经说了「已暂停」, 不重复
  if (!worker?.paused || !worker.paused_at || resume?.pending) return null;
  const time = new Date(worker.paused_at).toLocaleString();
  return (
    <Alert color="yellow" icon={<IconPlayerPause size={16} />} style={{ flexShrink: 0 }}>
      <Text size="sm">
        {t(worker.paused_by === "system" ? "worker.pausedBySystem" : "worker.pausedByUser", {
          time,
        })}
      </Text>
    </Alert>
  );
}
