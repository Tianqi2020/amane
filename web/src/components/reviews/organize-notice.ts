// (fork) 审核裁决之后的整理提示: 已排了几个整理任务, 以及需要手动整理.
import { notifications } from "@mantine/notifications";
import i18n from "i18next";
import { notificationColor } from "@/lib/ui-colors";

export function notifyOrganizeQueued(num: number) {
  if (num > 0) {
    notifications.show({
      message: i18n.t("nfoReviews:organizeQueued", { num }),
      color: notificationColor("submitted"),
    });
  }
}

export function notifyOrganize(res: {
  organize_task_ids: readonly unknown[];
  organize_manual?: boolean;
}) {
  notifyOrganizeQueued(res.organize_task_ids.length);
  if (res.organize_manual) {
    notifications.show({
      message: i18n.t("nfoReviews:organizeManual"),
      color: notificationColor("warning"),
    });
  }
}
