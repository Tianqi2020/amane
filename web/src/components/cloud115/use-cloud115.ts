// (fork) 115 网盘页共用: 状态轮询、任务提交与失效刷新.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115ApplyMutation,
  cloud115ScanMutation,
  cloud115ScanStopMutation,
  cloud115StatusOptions,
  cloud115UndoMutation,
  listTasksQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { notifications } from "@mantine/notifications";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { notificationColor } from "@/lib/ui-colors";

/** 盘点 / 整理在跑时的轮询间隔. */
const RUNNING_POLL_MS = 5_000;

export function useCloud115Status() {
  return useQuery({
    ...cloud115StatusOptions(),
    refetchInterval: (query) =>
      query.state.data?.scanning || query.state.data?.applying ? RUNNING_POLL_MS : false,
  });
}

const DATA_QUERIES = [
  "cloud115Status",
  "cloud115Plan",
  "cloud115Files",
  "cloud115Batches",
  "cloud115Batch",
  "cloud115Movie",
  "cloud115Sources",
  "cloud115RepackStatus",
  "cloud115RepackOriginals",
  "cloud115RepackOriginal",
  "cloud115Jobs",
  "cloud115JobsStatus",
  "cloud115JobsCopies",
  "cloud115JobsLeftBehind",
  "cloud115JobsCloudLeftBehind",
  "listDownloads",
] as const;

/** 索引、清单或操作记录变了: 115 页与影片详情的查询 (不管参数) 全部重取. */
export function useRefreshCloud115(): () => void {
  const queryClient = useQueryClient();
  return useCallback(() => {
    for (const id of DATA_QUERIES) {
      void queryClient.invalidateQueries({ queryKey: [{ _id: id }] });
    }
  }, [queryClient]);
}

/** 盘点或整理从「在跑」变成「跑完」时, 把清单、文件与操作记录重取一遍; 挂在 115 页上, 任何分页都生效. */
export function useRefreshWhenDone(): void {
  const { data } = useCloud115Status();
  const refresh = useRefreshCloud115();
  const running = data?.scanning === true || data?.applying === true;
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) refresh();
    wasRunning.current = running;
  }, [running, refresh]);
}

/** 提交盘点、执行、撤销 (都只是排进后台, 用「已提交」的颜色提示), 以及停下盘点. */
export function useCloud115Tasks() {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const onSuccess = () => {
    notifications.show({ message: t("submitted"), color: notificationColor("submitted") });
    refresh();
  };
  const invalidates = [listTasksQueryKey()];
  const scan = useAppMutation({
    mutationOptions: cloud115ScanMutation(),
    invalidates,
    onSuccess,
  });
  const apply = useAppMutation({
    mutationOptions: cloud115ApplyMutation(),
    invalidates,
    onSuccess,
  });
  const undo = useAppMutation({
    mutationOptions: cloud115UndoMutation(),
    invalidates,
    onSuccess,
  });
  // 停下是当场完成的 (接口等到任务真正停住才返回), 不提示「已提交」
  const stopScan = useAppMutation({
    mutationOptions: cloud115ScanStopMutation(),
    invalidates,
    onSuccess: refresh,
  });
  return { scan, apply, undo, stopScan };
}
