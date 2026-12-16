import { Group, Loader, Modal, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  backfillDiscardMovieNfoMutation,
  getTaskOptions,
} from "@/client/@tanstack/react-query.gen";
import { DiscardMovieNfoResultView } from "@/components/task/discard-movie-nfo-result";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";

const POLL_MS = 1500;

/**
 * 给已弃置的影片补写 movie.nfo (只在用户点击时才排任务), 对话框里跟进进度并显示结果.
 * (fork) 一次性维护动作, 原是设置页「弃置」一节顶部的卡片, 现在挂在任务页的「更多」菜单里:
 * `start` 先确认再排任务, `dialog` 要渲染在菜单之外 (菜单收起会卸载下拉内容).
 */
export function useDiscardMovieNfo() {
  const { t } = useTranslation("settings");
  const [taskId, setTaskId] = useState<number | null>(null);
  const mutation = useAppMutation({
    mutationOptions: backfillDiscardMovieNfoMutation(),
    onSuccess: (data) => setTaskId(data.task_id),
  });

  async function start() {
    const ok = await confirm({
      title: t("discardMovieNfo.confirmTitle"),
      message: t("discardMovieNfo.confirmBody"),
      confirmLabel: t("discardMovieNfo.run"),
      danger: false,
    });
    if (ok) mutation.mutate({});
  }

  const dialog = (
    <Modal
      opened={taskId !== null}
      onClose={() => setTaskId(null)}
      title={t("discardMovieNfo.dialogTitle")}
      size="lg"
      centered
    >
      {taskId !== null ? <TaskProgress taskId={taskId} /> : null}
    </Modal>
  );
  return { start, pending: mutation.isPending, label: t("discardMovieNfo.run"), dialog };
}

function TaskProgress({ taskId }: { taskId: number }) {
  const { t } = useTranslation("settings");
  const { data } = useQuery({
    ...getTaskOptions({ path: { task_id: taskId } }),
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status === "done" || status === "failed" ? false : POLL_MS;
    },
  });
  if (!data || data.status === "queued" || data.status === "running") {
    return (
      <Group gap="xs">
        <Loader size="sm" />
        <Text size="sm">{t("discardMovieNfo.running")}</Text>
      </Group>
    );
  }
  if (data.status === "failed" || data.result?.type !== "discard_movie_nfo") {
    return (
      <Text size="sm" c="red">
        {data.error ?? t("discardMovieNfo.failed")}
      </Text>
    );
  }
  return <DiscardMovieNfoResultView result={data.result} />;
}
