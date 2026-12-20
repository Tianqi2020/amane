import { notifications } from "@mantine/notifications";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  addDownloadsMutation,
  cancelDownloadsMutation,
  researchDownloadsMutation,
  startDownloadsMutation,
} from "@/client/@tanstack/react-query.gen";
import type { DownloadActionResponse } from "@/client/types.gen";
import { invalidateSeriesQueries } from "@/components/series/series-queries";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";

type AddSource = "series" | "alerts" | "meta" | "list";

/** 下载相关的请求变了, 系列页 (作品卡与新片)、下载列表、影片详情与论坛状态都要重读. */
export function invalidateDownloadQueries(queryClient: ReturnType<typeof useQueryClient>): void {
  invalidateSeriesQueries(queryClient);
  void queryClient.invalidateQueries({ queryKey: [{ _id: "listDownloads" }] });
  void queryClient.invalidateQueries({
    queryKey: [{ _id: "getDownloadByNumber" }],
  });
  void queryClient.invalidateQueries({ queryKey: [{ _id: "forumStatus" }] });
  void queryClient.invalidateQueries({
    queryKey: [{ _id: "listForumTracking" }],
  });
}

/** 加入 / 取消 / 重新搜索 / 开始 的共用动作 (下载列表页、系列作品卡、新片、影片详情共用), 统一提示与刷新. */
export function useDownloadActions(source: AddSource = "list") {
  const { t } = useTranslation(["forum", "common"]);
  const queryClient = useQueryClient();
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: notificationColor("error"),
    });
  const refresh = () => invalidateDownloadQueries(queryClient);
  const add = useMutation({
    ...addDownloadsMutation(),
    onSuccess: (res: DownloadActionResponse) => {
      const inLibrary = res.results.filter((r) => r.result === "in_library").length;
      const added = res.results.filter((r) => r.result === "added").length;
      if (inLibrary > 0 && added === 0) {
        notifications.show({
          message: t("forum:download.toast.inLibrary"),
          color: notificationColor("warning"),
        });
      } else {
        notifications.show({
          message: t("forum:download.toast.added", { count: added }),
          color: notificationColor("success"),
        });
      }
      refresh();
    },
    onError,
  });
  const cancel = useMutation({
    ...cancelDownloadsMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("forum:download.toast.canceled"),
        color: notificationColor("success"),
      });
      refresh();
    },
    onError,
  });
  const research = useMutation({
    ...researchDownloadsMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("forum:download.toast.researched"),
        color: notificationColor("success"),
      });
      refresh();
    },
    onError,
  });
  const start = useMutation({
    ...startDownloadsMutation(),
    onSuccess: (_res, vars) => {
      notifications.show({
        message:
          vars.body.mode === "now"
            ? t("forum:download.toast.startedNow")
            : t("forum:download.toast.scheduled"),
        color: notificationColor("submitted"),
      });
      refresh();
    },
    // 论坛总开关关着 (409 forum_disabled) 由调用方弹窗询问, 这里不重复报错
    onError: (err) => {
      if (extractErrorMessage(err, "") !== "forum_disabled") onError(err);
    },
  });
  return {
    add: (numbers: string[]) => add.mutate({ body: { numbers, source } }),
    cancel: (numbers: string[]) => cancel.mutate({ body: { numbers } }),
    research: (numbers: string[]) => research.mutate({ body: { numbers } }),
    start,
    adding: add.isPending,
    canceling: cancel.isPending,
    researching: research.isPending,
  };
}
