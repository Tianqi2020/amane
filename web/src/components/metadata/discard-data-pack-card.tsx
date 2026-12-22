import { notifications } from "@mantine/notifications";
import { useTranslation } from "react-i18next";
import { backfillDiscardDataPackMutation } from "@/client/@tanstack/react-query.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";

/**
 * (fork) 给存量弃置片补写 .data 与 .internal 包 (只在用户点击时才排任务), 入口在 数据 › 占用与清理 的维护按钮行. 任务排进队列后被搁置 (worker.held_types),
 * 要在任务页放行才跑, 结果在任务记录里看; 这里只确认、提交并提示.
 */
export function useDiscardDataPack() {
  const { t } = useTranslation("settings");
  const mutation = useAppMutation({
    mutationOptions: backfillDiscardDataPackMutation(),
    onSuccess: () => notifications.show({ message: t("discardDataPack.running"), color: "blue" }),
  });

  async function start() {
    const ok = await confirm({
      title: t("discardDataPack.confirmTitle"),
      message: t("discardDataPack.confirmBody"),
      confirmLabel: t("discardDataPack.run"),
      danger: false,
    });
    if (ok) mutation.mutate({});
  }

  return { start, pending: mutation.isPending, label: t("discardDataPack.run") };
}
