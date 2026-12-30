// (fork) 弃置片与 115: 把包传上去; 包只在 115 上时先取回, 再自动撤销弃置.
import { Button, Group, Stack, Text } from "@mantine/core";
import { IconCloudDownload, IconCloudUpload } from "@tabler/icons-react";
import { useEffect, useRef } from "react";
import { notifications } from "@mantine/notifications";
import { useTranslation } from "react-i18next";
import { cloud115Jobs } from "@/client/sdk.gen";
import type { Cloud115JobItem } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { notificationColor } from "@/lib/ui-colors";
import { JobState } from "./transfers-tab";
import { useFilmTransfers, useTransferActions } from "./use-transfers";

export function DiscardCloudActions({
  metadataId,
  unsent,
  away,
  onRestoring,
}: {
  metadataId: number;
  /** 本机有包还没传到 115. */
  unsent: boolean;
  /** 本机缺的包 115 上都有. */
  away: boolean;
  /** 包取回来了, 撤销任务已经提交. */
  onRestoring: (taskId: number) => void;
}) {
  const { t } = useTranslation(["cloud115", "common"]);
  const jobs = useFilmTransfers(metadataId).filter(
    (job) => job.kind === "upload" || job.kind === "undiscard",
  );
  const { upload, undiscard } = useTransferActions();
  const fetching = jobs.find((job) => job.kind === "undiscard")?.id;
  useWhenGone(fetching, () => {
    void cloud115Jobs({
      query: { metadata_id: metadataId, status: ["done"] },
      throwOnError: true,
    })
      .then(({ data }) => {
        const done = data.items.find((job: Cloud115JobItem) => job.kind === "undiscard");
        if (done?.task_id != null) onRestoring(done.task_id);
      })
      .catch((err: unknown) =>
        notifications.show({
          message: extractErrorMessage(err, t("common:toast.operationFailed")),
          color: notificationColor("error"),
        }),
      );
  });
  const film = { body: { metadata_ids: [metadataId] } };
  const askFetch = () => {
    void confirm({
      title: t("discard.fetch"),
      message: t("discard.fetchConfirm"),
      confirmLabel: t("discard.fetch"),
      danger: false,
    }).then((ok) => {
      if (ok) undiscard.mutate(film);
    });
  };
  const askUpload = () => {
    void confirm({
      title: t("discard.upload"),
      message: t("discard.uploadConfirm"),
      confirmLabel: t("discard.upload"),
      danger: false,
    }).then((ok) => {
      if (ok) upload.mutate(film);
    });
  };
  if (!unsent && !away && jobs.length === 0) return null;
  return (
    <Stack gap="xs" data-testid="cloud115-discard">
      <Group gap="xs">
        {away && (
          <Button
            size="xs"
            variant="light"
            leftSection={<IconCloudDownload size={14} />}
            loading={undiscard.isPending}
            disabled={jobs.length > 0}
            onClick={askFetch}
          >
            {t("discard.fetch")}
          </Button>
        )}
        {unsent && (
          <Button
            size="xs"
            variant="light"
            leftSection={<IconCloudUpload size={14} />}
            loading={upload.isPending}
            disabled={jobs.length > 0}
            onClick={askUpload}
          >
            {t("discard.upload")}
          </Button>
        )}
      </Group>
      <FilmJobs jobs={jobs} />
    </Stack>
  );
}

/** 一部影片正在做的传输. */
export function FilmJobs({ jobs }: { jobs: Cloud115JobItem[] }) {
  const { t } = useTranslation("cloud115");
  return jobs.map((job) => (
    <Group key={job.id} gap="xs" align="flex-start" wrap="nowrap">
      <Text size="sm" style={{ flexShrink: 0 }}>
        {t(`transfers.kind.${job.kind}`)}
      </Text>
      <JobState job={job} />
    </Group>
  ));
}

/** ``id`` 从有变成没有时调一次. */
function useWhenGone(id: number | undefined, onGone: () => void) {
  const last = useRef(id);
  const callback = useRef(onGone);
  useEffect(() => {
    callback.current = onGone;
  });
  useEffect(() => {
    if (last.current !== undefined && id === undefined) callback.current();
    last.current = id;
  }, [id]);
}
