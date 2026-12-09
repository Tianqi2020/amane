import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import {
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
  /** 提交重试; 单条同步完成, 多条放后台并轮询进度. */
  retry: (body: NfoRetryRequest) => void;
  submitting: boolean;
  /** 本页提交中或后台仍在重试的条目 id. */
  isBusyField: (id: number) => boolean;
  isBusyIdentity: (id: number) => boolean;
  /** 后台批量的进度; 没有批量在跑时为 undefined. */
  progress: NfoRetryStatus | undefined;
}

function summarize(res: NfoRetryResponse) {
  const count = (outcome: string) => res.items.filter((i) => i.outcome === outcome).length;
  return {
    decided: count("decided"),
    pending: count("pending"),
    rescrape: count("rescrape"),
    skipped: count("skipped"),
  };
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

  // 后台批量跑完 (running 由 true 变 false): 刷新列表并给出总结.
  const wasRunning = useRef(false);
  const running = status.data?.running === true;
  useEffect(() => {
    if (wasRunning.current && !running && status.data != null) {
      refreshLists();
      notifications.show({
        message: t("retry.batchDone", {
          decided: status.data.decided,
          pending: status.data.pending,
          rescrape: status.data.rescrape,
        }),
        color: "teal",
      });
    }
    wasRunning.current = running;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running]);

  const mutation = useMutation({
    ...retryNfoReviewsMutation(),
    onSuccess: (res) => {
      if (res.accepted_fields + res.accepted_identities === 0) {
        notifications.show({
          message: t("retry.nothing", { inFlight: res.skipped_in_flight }),
          color: "yellow",
        });
        return;
      }
      if (res.background) {
        notifications.show({
          message: t("retry.started", { num: res.accepted_fields + res.accepted_identities }),
          color: "blue",
        });
        void queryClient.invalidateQueries({ queryKey: nfoRetryStatusQueryKey() });
        return;
      }
      refreshLists();
      const s = summarize(res);
      notifications.show({
        message:
          s.rescrape > 0
            ? t("retry.rescraped")
            : s.decided > 0
              ? t("retry.decided")
              : t("retry.stillPending"),
        color: s.rescrape > 0 ? "blue" : s.decided > 0 ? "teal" : "yellow",
      });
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
    retry: (req) => mutation.mutate({ body: req }),
    submitting: mutation.isPending,
    isBusyField: (id) => busyFields.has(id) || (body?.field_review_ids ?? []).includes(id),
    isBusyIdentity: (id) =>
      busyIdentities.has(id) || (body?.identity_review_ids ?? []).includes(id),
    progress: running ? status.data : undefined,
  };
}
