import { notifications } from "@mantine/notifications";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { listTasks, restartServer } from "@/client/sdk.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { notificationColor } from "@/lib/ui-colors";

/**
 * 重启服务器: 先查运行中的任务并确认, 确认后才重启 (仅监督者在场时后端放行).
 * `message` 给了就作为确认框正文的开头 (例如说明哪些设置要重启才生效).
 */
export function useRestartServer() {
  const { t } = useTranslation("common");
  return useMutation({
    mutationFn: async (message?: string) => {
      const { data } = await listTasks({
        query: { status: ["running"], limit: 1 },
        throwOnError: true,
      });
      const running = data.total;
      const tail =
        running > 0 ? t("about.restartRunning", { count: running }) : t("about.restartConfirm");
      const ok = await confirm({
        title: t("about.restart"),
        message: message ? `${message} ${tail}` : tail,
        danger: running > 0,
      });
      if (!ok) return false;
      await restartServer({ throwOnError: true });
      return true;
    },
    onSuccess: (did) => {
      if (did) {
        notifications.show({
          color: notificationColor("submitted"),
          message: t("about.restarting"),
        });
      }
    },
    onError: (error) => {
      notifications.show({
        color: notificationColor("error"),
        message: extractErrorMessage(error, t("toast.operationFailed")),
      });
    },
  });
}
