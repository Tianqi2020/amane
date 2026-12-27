// (fork) 视频转码: 状态轮询与各项操作.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import { useTranslation } from "react-i18next";
import {
  getSystemAlertsQueryKey,
  listTasksQueryKey,
  transcodeAddMutation,
  transcodeCancelMutation,
  transcodeDropOutputMutation,
  transcodeOriginalsMoveMutation,
  transcodePauseMutation,
  transcodeRecompareMutation,
  transcodeReplaceMutation,
  transcodeRestoreMutation,
  transcodeResumeMutation,
  transcodeRetryMutation,
  transcodeStatusOptions,
  transcodeTopMutation,
  transcodeUploadMutation,
} from "@/client/@tanstack/react-query.gen";
import type { TranscodeStatusResponse } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";

const WORKING_POLL_MS = 3_000;
const WAITING_POLL_MS = 15_000;

/** 正在转时看得勤; 有排着的 (等显卡、等时段) 隔一会看一次. */
export function transcodePoll(status: TranscodeStatusResponse | undefined): number | false {
  if (status === undefined) return false;
  if (status.phase === "working") return WORKING_POLL_MS;
  const left = (status.counts.pending ?? 0) + (status.counts.working ?? 0);
  return left + (status.counts.waiting ?? 0) + status.turning > 0 ? WAITING_POLL_MS : false;
}

export function useTranscodeStatus() {
  return useQuery({
    ...transcodeStatusOptions(),
    refetchInterval: (query) => transcodePoll(query.state.data),
  });
}

const DATA_QUERIES = ["transcodeStatus", "transcodeJobs", "transcodeOriginals"] as const;

/** 队列变了: 转码页的查询 (不管参数) 全部重取. */
export function useRefreshTranscode(): () => void {
  const queryClient = useQueryClient();
  return useCallback(() => {
    for (const id of DATA_QUERIES) {
      void queryClient.invalidateQueries({ queryKey: [{ _id: id }] });
    }
  }, [queryClient]);
}

export function useTranscodeActions() {
  const { t } = useTranslation("transcode");
  const onSuccess = useRefreshTranscode();
  const invalidates = [getSystemAlertsQueryKey()];
  return {
    pause: useAppMutation({ mutationOptions: transcodePauseMutation(), invalidates, onSuccess }),
    resume: useAppMutation({ mutationOptions: transcodeResumeMutation(), invalidates, onSuccess }),
    add: useAppMutation({
      mutationOptions: transcodeAddMutation(),
      successToast: ({ changed: count }) => t("done.added", { count }),
      toastKind: "submitted",
      onSuccess,
    }),
    retry: useAppMutation({
      mutationOptions: transcodeRetryMutation(),
      successToast: ({ changed: count }) =>
        count > 0 ? t("done.added", { count }) : t("done.cannotRestart"),
      toastKind: ({ changed }) => (changed > 0 ? "submitted" : "warning"),
      onSuccess,
    }),
    cancel: useAppMutation({
      mutationOptions: transcodeCancelMutation(),
      successToast: ({ changed: count }) => t("done.canceled", { count }),
      onSuccess,
    }),
    top: useAppMutation({ mutationOptions: transcodeTopMutation(), onSuccess }),
    recompare: useAppMutation({
      mutationOptions: transcodeRecompareMutation(),
      successToast: ({ changed: count }) =>
        count > 0 ? t("done.added", { count }) : t("done.cannotCompare"),
      toastKind: ({ changed }) => (changed > 0 ? "submitted" : "warning"),
      onSuccess,
    }),
    replace: useAppMutation({
      mutationOptions: transcodeReplaceMutation(),
      invalidates: [listTasksQueryKey()],
      successToast: () => t("done.replacing"),
      toastKind: "submitted",
      onSuccess,
    }),
    restore: useAppMutation({
      mutationOptions: transcodeRestoreMutation(),
      invalidates: [listTasksQueryKey()],
      successToast: () => t("done.replacing"),
      toastKind: "submitted",
      onSuccess,
    }),
    upload: useAppMutation({
      mutationOptions: transcodeUploadMutation(),
      successToast: ({ changed: count }) => t("done.uploading", { count }),
      toastKind: "submitted",
      onSuccess,
    }),
    move: useAppMutation({
      mutationOptions: transcodeOriginalsMoveMutation(),
      successToast: ({ changed: count }) => t("done.moving", { count }),
      toastKind: "submitted",
      onSuccess,
    }),
    drop: useAppMutation({
      mutationOptions: transcodeDropOutputMutation(),
      successToast: ({ changed: count }) => t("done.dropped", { count }),
      onSuccess,
    }),
  };
}
