import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getTaskOptions,
  listCostarRecordsQueryKey,
  listDuplicateReviewsQueryKey,
  listFacetDedupReviewsQueryKey,
  listIdentityReviewsQueryKey,
  listImageReviewsQueryKey,
  listNfoReviewsQueryKey,
  listRejudgeLogQueryKey,
  listSeriesFolderReviewsQueryKey,
  listUnmaskRecordsQueryKey,
  listUnresolvedQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { rejudgeReviews } from "@/client/sdk.gen";
import type { RejudgeKind, RejudgePreviewItem } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";

const POLL_MS = 2000;

/** 重审接口的失败: 带 HTTP 状态, 409 表示预估已过期. */
export class RejudgeHttpError extends Error {
  readonly status: number;
  readonly body: unknown;
  constructor(status: number, body: unknown) {
    super(extractErrorMessage(body, `HTTP ${status}`));
    this.status = status;
    this.body = body;
  }
}

/** 执行选项 (复选框). */
export interface RejudgeOptions {
  rescrapeNeeded: boolean;
  syncNfo: boolean;
}

/** 重审可能改动的各审核列表与汇总 (重审跨 tab 联动, 一并刷新). */
export function invalidateReviewQueries(queryClient: ReturnType<typeof useQueryClient>) {
  const keys = [
    listNfoReviewsQueryKey(),
    listSeriesFolderReviewsQueryKey(),
    listDuplicateReviewsQueryKey(),
    listIdentityReviewsQueryKey(),
    listFacetDedupReviewsQueryKey(),
    listCostarRecordsQueryKey(),
    listUnmaskRecordsQueryKey(),
    listImageReviewsQueryKey(),
    listUnresolvedQueryKey(),
    listRejudgeLogQueryKey(),
  ];
  for (const queryKey of keys) void queryClient.invalidateQueries({ queryKey });
}

/** 一类审核的「重审」: 预估 -> 确认 -> 执行 (带预估 token) -> 轮询任务 -> 刷新列表. */
export function useRejudge(kind: RejudgeKind) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [preview, setPreview] = useState<RejudgePreviewItem | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [taskId, setTaskId] = useState<number | null>(null);
  const handledTask = useRef<number | null>(null);

  const estimateMutation = useMutation({
    mutationFn: async (): Promise<RejudgePreviewItem> => {
      const res = await rejudgeReviews({ path: { kind }, body: { dry_run: true } });
      if (res.data?.preview == null)
        throw new RejudgeHttpError(res.response?.status ?? 0, res.error);
      return res.data.preview;
    },
    onSuccess: (p) => {
      setError(null);
      setPreview(p);
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });

  const executeMutation = useMutation({
    mutationFn: async (opts: RejudgeOptions): Promise<number> => {
      const res = await rejudgeReviews({
        path: { kind },
        body: {
          dry_run: false,
          confirm: true,
          token: preview?.token ?? null,
          rescrape_needed: opts.rescrapeNeeded,
          sync_nfo: opts.syncNfo,
        },
      });
      if (res.data?.task_id == null)
        throw new RejudgeHttpError(res.response?.status ?? 0, res.error);
      return res.data.task_id;
    },
    onSuccess: (id) => {
      setError(null);
      setTaskId(id);
      notifications.show({
        message: t("rejudge.submitted"),
        color: notificationColor("submitted"),
      });
    },
    onError: (err) => {
      if (err instanceof RejudgeHttpError && err.status === 409) {
        // 预估之后审核行又变了: 提示并自动重新预估.
        notifications.show({
          message: t("rejudge.stale"),
          color: notificationColor("warning"),
        });
        estimateMutation.mutate();
        return;
      }
      setError(extractErrorMessage(err, t("common:toast.operationFailed")));
    },
  });

  const task = useQuery({
    ...getTaskOptions({ path: { task_id: taskId ?? 0 } }),
    enabled: taskId != null,
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status === "done" || status === "failed" ? false : POLL_MS;
    },
  });
  const taskStatus = task.data?.status;
  useEffect(() => {
    if (taskId == null || task.data == null) return;
    if (taskStatus !== "done" && taskStatus !== "failed") return;
    if (handledTask.current === taskId) return;
    handledTask.current = taskId;
    invalidateReviewQueries(queryClient);
    if (taskStatus === "failed") {
      notifications.show({
        message: task.data.error ?? t("common:toast.operationFailed"),
        color: notificationColor("error"),
      });
      return;
    }
    const result = task.data.result;
    if (result?.type === "review_rejudge" && result.stale === true) {
      notifications.show({ message: t("rejudge.stale"), color: notificationColor("warning") });
      return;
    }
    const applied = result?.type === "review_rejudge" ? (result.applied ?? {}) : {};
    const skipped = result?.type === "review_rejudge" ? (result.skipped_changed ?? 0) : 0;
    notifications.show({
      message: t("rejudge.done", {
        auto: applied.auto ?? 0,
        withdraw: applied.withdraw ?? 0,
        retag: applied.retag ?? 0,
        skipped,
      }),
      color: notificationColor("success"),
    });
  }, [taskId, taskStatus, task.data, queryClient, t]);

  return {
    preview,
    error,
    estimating: estimateMutation.isPending,
    /** 提交后到任务结束: 按钮保持忙碌, 防止重复提交. */
    running:
      executeMutation.isPending ||
      (taskId != null && taskStatus !== "done" && taskStatus !== "failed"),
    submitting: executeMutation.isPending,
    estimate: (onReady?: () => void) =>
      estimateMutation.mutate(undefined, { onSuccess: () => onReady?.() }),
    execute: (opts: RejudgeOptions) => executeMutation.mutate(opts),
    clearError: () => setError(null),
  };
}
