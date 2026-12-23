// (fork) 与 115 传输: 状态轮询、开关与排队.
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  cloud115JobsCancelMutation,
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
} from "@/client/@tanstack/react-query.gen";
import type { Cloud115JobItem, Cloud115JobsStatus } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useRefreshCloud115 } from "./use-cloud115";

export const TRANSFER_POLL_MS = 3_000;

/** 还没做完的几种状态. */
export const LIVE_JOB_STATUSES = ["pending", "working", "waiting", "problem"] as const;

const moving = (counts: Cloud115JobsStatus["counts"]) =>
  (counts.pending ?? 0) + (counts.working ?? 0) > 0;

export function useTransferStatus() {
  return useQuery({
    ...cloud115JobsStatusOptions(),
    refetchInterval: (query) =>
      query.state.data !== undefined && moving(query.state.data.counts) ? TRANSFER_POLL_MS : false,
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
      onSuccess,
    }),
    upload: useAppMutation({
      mutationOptions: cloud115JobsUploadMutation(),
      successToast: queued,
      onSuccess,
    }),
    undiscard: useAppMutation({
      mutationOptions: cloud115JobsUndiscardMutation(),
      successToast: queued,
      onSuccess,
    }),
    relocate: useAppMutation({
      mutationOptions: cloud115JobsRelocateMutation(),
      successToast: queued,
      onSuccess,
    }),
    fetch: useAppMutation({
      mutationOptions: cloud115JobsFetchMutation(),
      successToast: () => t("transfers.queued", { count: 1 }),
      onSuccess,
    }),
  };
}
