import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import {
  cancelNfoRetryMutation,
  listIdentityReviewsQueryKey,
  listNfoReviewsQueryKey,
  nfoRetryStatusOptions,
  nfoRetryStatusQueryKey,
  retryNfoReviewsMutation,
} from "@/client/@tanstack/react-query.gen";
import type { NfoRetryRequest, NfoRetryResponse, NfoRetryStatus } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";

const POLL_MS = 1500;

export interface ReviewRetry {
  /** 提交重试; 请求成功后调用 onAccepted (409 等失败时不调用, 调用方的选择得以保留). */
  retry: (body: NfoRetryRequest, onAccepted?: () => void) => void;
  submitting: boolean;
  /** 本页提交中或后台仍在重试的条目 id. */
  isBusyField: (id: number) => boolean;
  isBusyIdentity: (id: number) => boolean;
  /** 后台批量的进度; 没有批量在跑时为 undefined. */
  progress: NfoRetryStatus | undefined;
  /** 后台还有条目在重试 (行上的人工按钮据此禁用). */
  cancel: () => void;
  cancelling: boolean;
}

function count(res: NfoRetryResponse, outcome: string) {
  return res.items.filter((i) => i.outcome === outcome).length;
}

/** 审核页「重试」: 提交、单条结果提示、后台批量的进度轮询与完成后刷新列表. */
export function useReviewRetry(): ReviewRetry {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();

  const status = useQuery({
    ...nfoRetryStatusOptions(),
    refetchInterval: (query) => (query.state.data?.running ? POLL_MS : false),
  });

  const refreshLists = () => {
    void queryClient.invalidateQueries({ queryKey: listNfoReviewsQueryKey() });
    void queryClient.invalidateQueries({ queryKey: listIdentityReviewsQueryKey() });
  };

  const finish = (s: NfoRetryStatus) => {
    refreshLists();
    notifications.show({
      message: t("retry.batchDone", {
        decided: s.decided,
        pending: s.pending,
        rescrape: s.rescrape,
        failed: s.failed,
        skipped: s.skipped,
      }),
      color: s.failed > 0 ? "yellow" : "teal",
    });
    if (s.organize_queued > 0) {
      notifications.show({
        message: t("organizeQueued", { num: s.organize_queued }),
        color: "blue",
      });
    }
  };

  // 后台批量跑完 (running 由 true 变 false): 刷新列表并给出总结.
  const wasRunning = useRef(false);
  const running = status.data?.running === true;
  useEffect(() => {
    if (wasRunning.current && !running && status.data != null) finish(status.data);
    wasRunning.current = running;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running]);

  const mutation = useMutation({
    ...retryNfoReviewsMutation(),
    onSuccess: (res) => {
      if (res.accepted_fields + res.accepted_identities === 0) {
        notifications.show({
          message:
            res.skipped_in_flight > 0
              ? t("retry.nothingInFlight", { inFlight: res.skipped_in_flight })
              : t("retry.nothingHandled"),
          color: "yellow",
        });
        return;
      }
      if (res.background) {
        notifications.show({
          message: t("retry.started", { num: res.accepted_fields + res.accepted_identities }),
          color: "blue",
        });
        // 批量可能在第一次轮询前就做完了: 主动取一次, 已结束就直接收尾.
        void queryClient
          .fetchQuery({ ...nfoRetryStatusOptions(), staleTime: 0 })
          .then((s) => {
            queryClient.setQueryData(nfoRetryStatusQueryKey(), s);
            if (!s.running) finish(s);
          })
          .catch((err: unknown) =>
            notifications.show({
              message: extractErrorMessage(err, t("common:toast.operationFailed")),
              color: "red",
            }),
          );
        return;
      }
      refreshLists();
      if (count(res, "failed") > 0) {
        notifications.show({ message: t("retry.failed"), color: "red" });
      } else if (count(res, "rescrape") > 0) {
        notifications.show({ message: t("retry.rescraped"), color: "blue" });
      } else if (count(res, "decided") > 0) {
        notifications.show({ message: t("retry.decided"), color: "teal" });
      } else if (count(res, "pending") > 0) {
        notifications.show({ message: t("retry.stillPending"), color: "yellow" });
      } else {
        notifications.show({ message: t("retry.nothingHandled"), color: "yellow" });
      }
      if (res.organize_task_ids.length > 0) {
        notifications.show({
          message: t("organizeQueued", { num: res.organize_task_ids.length }),
          color: "blue",
        });
      }
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  const cancel = useMutation({
    ...cancelNfoRetryMutation(),
    onSuccess: (s) => {
      queryClient.setQueryData(nfoRetryStatusQueryKey(), s);
      refreshLists();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  const body = mutation.isPending ? mutation.variables?.body : undefined;
  const busyFields = new Set(status.data?.busy_field_review_ids ?? []);
  const busyIdentities = new Set(status.data?.busy_identity_review_ids ?? []);

  return {
    retry: (req, onAccepted) => mutation.mutate({ body: req }, { onSuccess: () => onAccepted?.() }),
    submitting: mutation.isPending,
    isBusyField: (id) => busyFields.has(id) || (body?.field_review_ids ?? []).includes(id),
    isBusyIdentity: (id) =>
      busyIdentities.has(id) || (body?.identity_review_ids ?? []).includes(id),
    progress: running ? status.data : undefined,
    cancel: () => cancel.mutate({}),
    cancelling: cancel.isPending,
  };
}
