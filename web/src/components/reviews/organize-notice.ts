// (fork) 审核裁决之后的整理提示: 已排了几个整理任务, 以及需要手动整理.
import { notifications } from "@mantine/notifications";
import i18n from "@/i18n";
import { notificationColor } from "@/lib/ui-colors";

export function notifyOrganize(res: {
  organize_task_ids: readonly unknown[];
  organize_manual?: boolean;
}) {
  if (res.organize_task_ids.length > 0) {
    notifications.show({
      message: i18n.t("nfoReviews:organizeQueued", { num: res.organize_task_ids.length }),
      color: notificationColor("submitted"),
    });
  }
  if (res.organize_manual) {
    notifications.show({
      message: i18n.t("nfoReviews:organizeManual"),
      color: notificationColor("warning"),
    });
  }
}
