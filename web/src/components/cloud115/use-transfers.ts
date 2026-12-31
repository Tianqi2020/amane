// (fork) 与 115 传输: 状态轮询、开关与排队.
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  cloud115JobsAcceptMutation,
  cloud115JobsReplaceOldTaskMutation,
  cloud115JobsAnotherPostMutation,
  cloud115JobsCancelMutation,
  cloud115JobsCloudMoveMutation,
  cloud115JobsCloudMutation,
  cloud115JobsFetchCloudMutation,
  cloud115JobsFetchMutation,
  cloud115JobsOptions,
  cloud115JobsPauseMutation,
  cloud115JobsRelocateMutation,
  cloud115JobsResumeMutation,
  cloud115JobsRetryMutation,
  cloud115JobsStatusOptions,
  cloud115JobsUndiscardMutation,
  cloud115JobsUploadMutation,
  getSystemAlertsQueryKey,
  listDownloadsQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { Cloud115JobItem, Cloud115JobsStatus } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useRefreshCloud115 } from "./use-cloud115";

const TRANSFER_POLL_MS = 3_000;
const WAITING_POLL_MS = 15_000;

/** 还没做完的几种状态. */
export const LIVE_JOB_STATUSES = ["pending", "working", "waiting", "problem"] as const;

/** 等着的 (115 正在云下载等) 隔一会就会自己往下走, 看得慢一些. */
export function transferPoll(counts: Cloud115JobsStatus["counts"]): number | false {
  if ((counts.pending ?? 0) + (counts.working ?? 0) > 0) return TRANSFER_POLL_MS;
  return (counts.waiting ?? 0) > 0 ? WAITING_POLL_MS : false;
}

export function useTransferStatus() {
  return useQuery({
    ...cloud115JobsStatusOptions(),
    refetchInterval: (query) =>
      query.state.data !== undefined && transferPoll(query.state.data.counts),
  });
}

/** 一部影片还没做完的传输. */
export function useFilmTransfers(metadataId: number): Cloud115JobItem[] {
  const { data } = useQuery({
    ...cloud115JobsOptions({ query: { metadata_id: metadataId, status: [...LIVE_JOB_STATUSES] } }),
    retry: false,
    refetchInterval: (query) =>
      query.state.data?.items.some((job) => job.status === "pending" || job.status === "working")
        ? TRANSFER_POLL_MS
        : false,
  });
  return data?.items ?? [];
}

export function useTransferActions() {
  const { t } = useTranslation("cloud115");
  const onSuccess = useRefreshCloud115();
  const invalidates = [getSystemAlertsQueryKey()];
  const downloads = [listDownloadsQueryKey()];
  const queued = ({ changed }: { changed: number }) => t("transfers.queued", { count: changed });
  return {
    pause: useAppMutation({ mutationOptions: cloud115JobsPauseMutation(), invalidates, onSuccess }),
    resume: useAppMutation({
      mutationOptions: cloud115JobsResumeMutation(),
      invalidates,
      onSuccess,
    }),
    cancel: useAppMutation({
      mutationOptions: cloud115JobsCancelMutation(),
      successToast: (data) => t("transfers.canceled", { count: data.changed }),
      onSuccess,
    }),
    retry: useAppMutation({
      mutationOptions: cloud115JobsRetryMutation(),
      successToast: queued,
      toastKind: "submitted",
      onSuccess,
    }),
    upload: useAppMutation({
      mutationOptions: cloud115JobsUploadMutation(),
      successToast: queued,
      toastKind: "submitted",
      onSuccess,
    }),
    undiscard: useAppMutation({
      mutationOptions: cloud115JobsUndiscardMutation(),
      successToast: queued,
      toastKind: "submitted",
      onSuccess,
    }),
    relocate: useAppMutation({
      mutationOptions: { ...cloud115JobsRelocateMutation(), onError: onSuccess },
      successToast: queued,
      toastKind: "submitted",
      onSuccess,
    }),
    download: useAppMutation({
      mutationOptions: cloud115JobsCloudMutation(),
      invalidates: downloads,
      successToast: ({ queued: count, skipped }) =>
        skipped.length === 0
          ? t("transfers.queued", { count })
          : t("cloudDownload.skipped", {
              count,
              noLinks: skipped.filter((item) => item.reason === "no_links").length,
            }),
      toastKind: ({ queued: count }) => (count > 0 ? "submitted" : "warning"),
      onSuccess,
    }),
    anotherPost: useAppMutation({
      mutationOptions: cloud115JobsAnotherPostMutation(),
      successToast: queued,
      toastKind: "submitted",
      onSuccess,
    }),
    accept: useAppMutation({
      mutationOptions: cloud115JobsAcceptMutation(),
      successToast: queued,
      toastKind: "submitted",
      onSuccess,
    }),
    replaceOld: useAppMutation({
      mutationOptions: cloud115JobsReplaceOldTaskMutation(),
      // (fork) 对不上时什么都没排
      successToast: (data) => (data.changed > 0 ? queued(data) : t("transfers.listChanged")),
      toastKind: ({ changed }) => (changed > 0 ? "submitted" : "warning"),
      onSuccess,
    }),
    fetchCloud: useAppMutation({
      mutationOptions: cloud115JobsFetchCloudMutation(),
      invalidates: downloads,
      successToast: queued,
      toastKind: "submitted",
      onSuccess,
    }),
    moveCloud: useAppMutation({
      mutationOptions: { ...cloud115JobsCloudMoveMutation(), onError: onSuccess },
      successToast: queued,
      toastKind: "submitted",
      onSuccess,
    }),
    fetch: useAppMutation({
      mutationOptions: cloud115JobsFetchMutation(),
      successToast: () => t("transfers.queued", { count: 1 }),
      toastKind: "submitted",
      onSuccess,
    }),
  };
}
