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
  listImageReviewGroupsQueryKey,
  listImageReviewsQueryKey,
  listNfoReviewsQueryKey,
  listRejudgeLogOptions,
  listRejudgeLogQueryKey,
  listSeriesFolderReviewsQueryKey,
  listUnmaskRecordsQueryKey,
  listUnresolvedQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { getTask, listRejudgeLog, rejudgeReviews, undoRejudgeTask } from "@/client/sdk.gen";
import type { RejudgeKind, RejudgePreviewItem } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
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

/** 等预估任务时的上限: 整体超时 / 排队太久没开跑 / 任务不见了. 到了就停止轮询并提示, 不无限等. */
const PREVIEW_MAX_WAIT_MS = 10 * 60 * 1000;
const PREVIEW_MAX_QUEUED_MS = 2 * 60 * 1000;

/** 预估任务没等到结果的原因 (界面据此提示); ``aborted`` 是组件卸载, 不提示. */
export class PreviewWaitError extends Error {
  readonly reason: "timeout" | "queued" | "gone" | "aborted";
  constructor(reason: "timeout" | "queued" | "gone" | "aborted") {
    super(reason);
    this.reason = reason;
  }
}

/** 可被 ``signal`` 打断的等待. */
function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) return reject(new PreviewWaitError("aborted"));
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(new PreviewWaitError("aborted"));
    };
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

/** 等预估任务结束并取出预估 (慢的预估转成任务接着算, 见后端 ``ASYNC_PREVIEW_SECONDS``); ``onWait`` 报已等秒数. 有出口: 整体超时、排队太久、任务不见了、组件卸载. */
async function waitForPreviewTask(
  taskId: number,
  signal: AbortSignal,
  onWait: (seconds: number) => void,
  pollMs = POLL_MS,
): Promise<RejudgePreviewItem> {
  const started = Date.now();
  for (;;) {
    if (signal.aborted) throw new PreviewWaitError("aborted");
    const res = await getTask({ path: { task_id: taskId } });
    const task = res.data;
    if (task == null) {
      if (res.response?.status === 404) throw new PreviewWaitError("gone");
      throw new RejudgeHttpError(res.response?.status ?? 0, res.error);
    }
    if (task.status === "failed") throw new RejudgeHttpError(500, task.error);
    if (task.status === "done") {
      const result = task.result;
      if (result?.type === "review_rejudge" && result.preview != null) {
        return { ...result.preview };
      }
      throw new RejudgeHttpError(500, task.error);
    }
    const waited = Date.now() - started;
    if (task.status === "queued" && waited > PREVIEW_MAX_QUEUED_MS)
      throw new PreviewWaitError("queued");
    if (waited > PREVIEW_MAX_WAIT_MS) throw new PreviewWaitError("timeout");
    onWait(Math.round(waited / 1000));
    await sleep(pollMs, signal);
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
    listImageReviewGroupsQueryKey(),
    listUnresolvedQueryKey(),
    listRejudgeLogQueryKey(),
  ];
  for (const queryKey of keys) void queryClient.invalidateQueries({ queryKey });
}

/** 重审范围: 不给为该类全部待审行; 给 ``metadataIds`` 只重审这些影片 (影片页 / 落盘前确认选中的影片). */
export interface RejudgeScope {
  metadataIds?: readonly number[];
}

/** 一类审核的「重审」: 预估 -> 确认 -> 执行 (带预估 token) -> 轮询任务 -> 刷新列表. */
export function useRejudge(kind: RejudgeKind, scope?: RejudgeScope) {
  const metadataIds = scope?.metadataIds != null ? [...scope.metadataIds] : null;
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [preview, setPreview] = useState<RejudgePreviewItem | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [taskId, setTaskId] = useState<number | null>(null);
  const handledTask = useRef<number | null>(null);
  /** 用户点掉了「撤销本次」入口的任务 (再次执行时设成新任务前的值). */
  const [dismissedTask, setDismissedTask] = useState<number | null>(null);

  /** 预估转后台之后已等的秒数; 没有在等时为 null. */
  const [backgroundSeconds, setBackgroundSeconds] = useState<number | null>(null);

  // 组件卸载时停止等预估任务 (不留着无限轮询).
  const abortRef = useRef<AbortController | null>(null);
  useEffect(() => () => abortRef.current?.abort(), []);

  const estimateMutation = useMutation({
    mutationFn: async (allSamples: boolean): Promise<RejudgePreviewItem> => {
      // 发请求之前就建: 请求在途时卸载或又点了一次, 返回后不再往下等.
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const { signal } = controller;
      const res = await rejudgeReviews({
        path: { kind },
        body: { dry_run: true, metadata_ids: metadataIds, all_samples: allSamples },
        signal,
      }).catch((err: unknown) => {
        if (signal.aborted) throw new PreviewWaitError("aborted");
        throw err;
      });
      if (signal.aborted) throw new PreviewWaitError("aborted");
      if (res.data?.preview != null) return res.data.preview;
      // 慢的预估转成任务接着算 (只读): 等它结束, 结果里带预估.
      if (res.data?.preview_task_id != null) {
        return await waitForPreviewTask(res.data.preview_task_id, signal, setBackgroundSeconds);
      }
      throw new RejudgeHttpError(res.response?.status ?? 0, res.error);
    },
    onSettled: () => setBackgroundSeconds(null),
    onSuccess: (p) => {
      setError(null);
      setPreview(p);
    },
    onError: (err) => {
      if (err instanceof PreviewWaitError) {
        if (err.reason === "aborted") return; // 组件卸载: 不提示
        notifications.show({
          message: t(`rejudge.preview.${err.reason}`),
          color: notificationColor("warning"),
        });
        return;
      }
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      });
    },
  });

  const executeMutation = useMutation({
    mutationFn: async (opts: RejudgeOptions): Promise<number> => {
      const res = await rejudgeReviews({
        path: { kind },
        body: {
          dry_run: false,
          confirm: true,
          metadata_ids: metadataIds,
          token: preview?.token ?? null,
          preview_id: preview?.preview_id ?? null, // (fork) 冻结预估范围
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
        estimateMutation.mutate(false);
        return;
      }
      const message = extractErrorMessage(err, t("common:toast.operationFailed"));
      setError(message);
      // 确认框在点执行时已经关了, 只写进框里用户看不到.
      notifications.show({ message, color: notificationColor("error") });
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
    const skippedGroups = result?.type === "review_rejudge" ? (result.skipped_groups ?? []) : [];
    // 冻结范围执行才会列出被跳过的行 id (最多 2000 个); 行数取 skipped_changed (总数), 不取列表长度
    const skippedRows =
      result?.type === "review_rejudge" && (result.skipped_ids ?? []).length > 0 ? skipped : 0;
    notifications.show({
      message:
        t("rejudge.done", {
          auto: applied.auto ?? 0,
          withdraw: applied.withdraw ?? 0,
          retag: applied.retag ?? 0,
          skipped,
        }) +
        (skippedGroups.length > 0
          ? ` ${t("rejudge.groupSkipped", { num: skippedGroups.length })}`
          : "") +
        (skippedRows > 0 ? ` ${t("rejudge.rowsSkipped", { num: skippedRows })}` : ""),
      color: notificationColor(skippedGroups.length > 0 || skippedRows > 0 ? "warning" : "success"),
    });
  }, [taskId, taskStatus, task.data, queryClient, t]);

  // 最近一次执行完的任务与它实际改动的行数: 结果处的「撤销本次」用 (渲染时推出, 不在 effect 里设状态).
  const taskResult = task.data?.result;
  // (fork) 中途失败 / 取消 / 续做时发现预估过期的任务: 已经改过的行照样能整批撤销
  const stale = taskResult?.type === "review_rejudge" && taskResult.stale === true;
  const partialRows = useRejudgeLogCount(taskStatus === "failed" || stale ? taskId : null);
  const done =
    taskId != null &&
    taskStatus === "done" &&
    taskId !== dismissedTask &&
    taskResult?.type === "review_rejudge" &&
    taskResult.stale !== true
      ? {
          taskId,
          applied: Object.values(taskResult.applied ?? {}).reduce((sum, n) => sum + n, 0),
        }
      : null;
  const finished =
    done ??
    (taskId != null && taskId !== dismissedTask && partialRows > 0
      ? { taskId, applied: partialRows }
      : null);

  return {
    preview,
    error,
    estimating: estimateMutation.isPending,
    backgroundSeconds,
    /** 提交后到任务结束: 按钮保持忙碌, 防止重复提交. */
    running:
      executeMutation.isPending ||
      (taskId != null && taskStatus !== "done" && taskStatus !== "failed"),
    submitting: executeMutation.isPending,
    estimate: (onReady?: () => void, allSamples = false) =>
      estimateMutation.mutate(allSamples, { onSuccess: () => onReady?.() }),
    finished,
    dismissFinished: () => setDismissedTask(taskId),
    execute: (opts: RejudgeOptions) => executeMutation.mutate(opts),
    clearError: () => setError(null),
  };
}

/** (fork) 这次任务还没撤销的重审日志条数 (中途失败、取消的任务结果里没有行数, 撤销入口按它给). */
export function useRejudgeLogCount(taskId: number | null): number {
  const logs = useQuery({
    ...listRejudgeLogOptions({ query: { task_id: taskId ?? 0, include_undone: false, limit: 1 } }),
    enabled: taskId != null,
  });
  return logs.data?.total ?? 0;
}

/**
 * 按任务整批撤销: 先查这次任务还没撤销的日志条数, 确认框里写明件数, 确认后从新到旧撤销;
 * 行之后又被改过的撤不了, 在结果里说明有几条没撤.
 */
export function useUndoRejudgeTask() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const mutation = useMutation({
    mutationFn: async (taskId: number): Promise<{ undone: number; failed: number } | null> => {
      const logs = await listRejudgeLog({
        query: { task_id: taskId, include_undone: false, limit: 1 },
      });
      const total = logs.data?.total ?? 0;
      if (total === 0) return { undone: 0, failed: 0 };
      const ok = await confirm({
        title: t("rejudge.undoTask.title"),
        message: t("rejudge.undoTask.message", { num: total }),
        confirmLabel: t("rejudge.undoTask.confirm"),
      });
      if (!ok) return null;
      const res = await undoRejudgeTask({ query: { task_id: taskId } });
      if (res.data == null) throw new RejudgeHttpError(res.response?.status ?? 0, res.error);
      return { undone: res.data.undone, failed: res.data.failed?.length ?? 0 };
    },
    onSuccess: (r) => {
      if (r == null) return;
      invalidateReviewQueries(queryClient);
      notifications.show({
        message: t("rejudge.undoTask.done", { undone: r.undone, failed: r.failed }),
        color: notificationColor(r.failed > 0 ? "warning" : "success"),
      });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  return { undoTask: (taskId: number) => mutation.mutate(taskId), undoing: mutation.isPending };
}
