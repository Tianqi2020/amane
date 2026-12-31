// (fork) 「原版核实」页共用: 后台重新打包的状态轮询、开关与逐份操作.
import { notifications } from "@mantine/notifications";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  cloud115RepackAbortMutation,
  cloud115RepackCheckMutation,
  cloud115RepackIgnoreMutation,
  cloud115RepackPauseMutation,
  cloud115RepackRetryMutation,
  cloud115RepackStartMutation,
  cloud115RepackStatusOptions,
  cloud115RepackUndoMutation,
  getSystemAlertsQueryKey,
  listTasksQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { notificationColor } from "@/lib/ui-colors";
import { useRefreshCloud115 } from "./use-cloud115";

/** 后台在跑或正在试传时的轮询间隔. */
export const REPACK_POLL_MS = 5_000;

export function useRepackStatus() {
  return useQuery({
    ...cloud115RepackStatusOptions(),
    refetchInterval: (query) =>
      query.state.data?.running || query.state.data?.check?.running ? REPACK_POLL_MS : false,
  });
}

export function useRepackActions() {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const submitted = () => {
    notifications.show({ message: t("submitted"), color: notificationColor("submitted") });
    refresh();
  };
  const alerts = [getSystemAlertsQueryKey()];
  const start = useAppMutation({
    mutationOptions: cloud115RepackStartMutation(),
    invalidates: alerts,
    onSuccess: submitted,
  });
  const pause = useAppMutation({
    mutationOptions: cloud115RepackPauseMutation(),
    invalidates: alerts,
    onSuccess: refresh,
  });
  const abort = useAppMutation({
    mutationOptions: cloud115RepackAbortMutation(),
    invalidates: alerts,
    onSuccess: refresh,
  });
  const check = useAppMutation({
    mutationOptions: cloud115RepackCheckMutation(),
    onSuccess: submitted,
  });
  const retry = useAppMutation({
    // 清单变了会回 409: 重取后界面上是现在这份.
    mutationOptions: { ...cloud115RepackRetryMutation(), onError: refresh },
    successToast: (data) => t("repack.retried", { count: data.changed }),
    toastKind: "submitted",
    onSuccess: refresh,
  });
  const ignore = useAppMutation({
    mutationOptions: cloud115RepackIgnoreMutation(),
    successToast: (data) => t("repack.ignored", { count: data.changed }),
    onSuccess: refresh,
  });
  const undo = useAppMutation({
    mutationOptions: cloud115RepackUndoMutation(),
    invalidates: [listTasksQueryKey()],
    onSuccess: submitted,
  });
  return { start, pause, abort, check, retry, ignore, undo };
}
