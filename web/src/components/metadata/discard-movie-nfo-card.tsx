import { Button, Group, Loader, Modal, Stack, Text } from "@mantine/core";
import { IconFileText } from "@tabler/icons-react";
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

/** 设置页「弃置」一节: 给已弃置的影片补写 movie.nfo (只在用户点击时才排任务), 对话框里跟进进度并显示结果. */
export function DiscardMovieNfoCard() {
  const { t } = useTranslation("settings");
  const [taskId, setTaskId] = useState<number | null>(null);
  const mutation = useAppMutation({
    mutationOptions: backfillDiscardMovieNfoMutation(),
    onSuccess: (data) => setTaskId(data.task_id),
  });

  async function handleClick() {
    const ok = await confirm({
      title: t("discardMovieNfo.confirmTitle"),
      message: t("discardMovieNfo.confirmBody"),
      confirmLabel: t("discardMovieNfo.run"),
      danger: false,
    });
    if (ok) mutation.mutate({});
  }

  return (
    <Stack gap="xs" mb="md">
      <Text size="sm" c="dimmed">
        {t("discardMovieNfo.description")}
      </Text>
      <Group>
        <Button
          leftSection={<IconFileText size={16} />}
          variant="light"
          loading={mutation.isPending}
          onClick={() => void handleClick()}
        >
          {t("discardMovieNfo.run")}
        </Button>
      </Group>
      <Modal
        opened={taskId !== null}
        onClose={() => setTaskId(null)}
        title={t("discardMovieNfo.dialogTitle")}
        size="lg"
        centered
      >
        {taskId !== null ? <TaskProgress taskId={taskId} /> : null}
      </Modal>
    </Stack>
  );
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
