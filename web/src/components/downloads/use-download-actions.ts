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
import { useConfirmOriginals } from "@/components/cloud115/use-confirm-originals";
import { invalidateSeriesQueries } from "@/components/series/series-queries";
import { useConfig } from "@/hooks/use-config";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { notificationColor } from "@/lib/ui-colors";

type AddSource = "series" | "alerts" | "meta" | "list" | "wanted";

/** 下载相关的请求变了, 系列页 (作品卡与新片)、下载列表、影片详情与论坛状态都要重读. */
export function invalidateDownloadQueries(queryClient: ReturnType<typeof useQueryClient>): void {
  invalidateSeriesQueries(queryClient);
  void queryClient.invalidateQueries({ queryKey: [{ _id: "listDownloads" }] });
  void queryClient.invalidateQueries({
    queryKey: [{ _id: "getDownloadByNumber" }],
  });
  void queryClient.invalidateQueries({ queryKey: [{ _id: "forumStatus" }] });
  // (fork) 片库里的「想要」状态跟着下载列表走
  void queryClient.invalidateQueries({ queryKey: [{ _id: "listMetadata" }] });
  void queryClient.invalidateQueries({ queryKey: [{ _id: "getMetadata" }] });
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
  // 加入 / 取消会写 JavLibrary 账号的「我想要」(真实账号, 测试模式也一样, 且不进记账、无法一键还原): 都先确认
  const { data: config } = useConfig();
  const confirmExternalWrite = async (): Promise<boolean> => {
    const testMode = config?.test_mode?.enabled;
    return confirm({
      title: testMode
        ? t("forum:download.testModeConfirm.title")
        : t("forum:download.accountConfirm.title"),
      message: testMode
        ? t("forum:download.testModeConfirm.body")
        : t("forum:download.accountConfirm.body"),
      confirmLabel: testMode
        ? t("forum:download.testModeConfirm.confirm")
        : t("forum:download.accountConfirm.confirm"),
      danger: false,
    });
  };
  const confirmOriginals = useConfirmOriginals();
  const add = useMutation({
    ...addDownloadsMutation(),
    onSuccess: (res: DownloadActionResponse) => {
      const inLibrary = res.results.filter((r) => r.result === "in_library").length;
      const added = res.results.filter((r) => r.result === "added").length;
      const archived = res.results.filter((r) => r.result === "archived").length;
      const onCloud = res.results.filter((r) => r.result === "on_cloud").length;
      if (added === 0 && (onCloud > 0 || archived > 0)) {
        // 同一批里两种都有时两样都提示 (取回的办法不同)
        if (onCloud > 0) {
          notifications.show({
            message: t("forum:download.toast.onCloud"),
            color: notificationColor("warning"),
          });
        }
        if (archived > 0) {
          notifications.show({
            message: t("forum:download.toast.archived"),
            color: notificationColor("warning"),
          });
        }
      } else if (inLibrary > 0 && added === 0) {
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
    onSuccess: (res: DownloadActionResponse, vars) => {
      // (fork) 已有论坛任务时接口不另排 (task_id 为空), 不能说「马上」.
      const waiting = res.task_id == null && res.results.some((r) => r.result === "scheduled");
      let key: "startedNow" | "startedWaiting" | "scheduled" = "scheduled";
      if (vars.body.mode === "now") key = waiting ? "startedWaiting" : "startedNow";
      notifications.show({
        message: t(`forum:download.toast.${key}`),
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
    add: async (numbers: string[]) => {
      if ((await confirmOriginals(numbers)) && (await confirmExternalWrite()))
        add.mutate({ body: { numbers, source } });
    },
    cancel: async (numbers: string[]) => {
      if (await confirmExternalWrite()) cancel.mutate({ body: { numbers } });
    },
    // 「再找一次」会把失败 / 站上没有的请求改回待加入, 之后真实写 JavLibrary 的「我想要」: 与加入、取消一样先确认
    research: async (numbers: string[]) => {
      if (await confirmExternalWrite()) research.mutate({ body: { numbers } });
    },
    start,
    adding: add.isPending,
    canceling: cancel.isPending,
    researching: research.isPending,
  };
}
