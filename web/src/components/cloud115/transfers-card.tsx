// (fork) 与 115 传输的开关: 现在在做什么、弃置的包要不要自动传、取回的影片放在哪.
import { Alert, Button, Group, Paper, Stack, Switch, Text, Title } from "@mantine/core";
import { IconCloudUpload, IconPlayerPause, IconPlayerPlay } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115JobsCloudLeftBehindOptions,
  cloud115JobsLeftBehindOptions,
  getConfigQueryKey,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import type { Cloud115JobsStatus, Cloud115LeftBehind } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { CloudFolderModal } from "./cloud-folder-modal";
import { FetchFolderModal } from "./fetch-folder-modal";
import { useRefreshCloud115 } from "./use-cloud115";
import { useTransferActions } from "./use-transfers";

export function TransfersCard({ status }: { status: Cloud115JobsStatus }) {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const { pause, resume, upload, relocate, moveCloud } = useTransferActions();
  const [choosing, setChoosing] = useState<"fetch" | "cloud" | null>(null);
  const left = useQuery({
    ...cloud115JobsLeftBehindOptions(),
    enabled: status.fetch_folder !== "",
  });
  const cloudLeft = useQuery(cloud115JobsCloudLeftBehindOptions());
  const auto = useAppMutation({
    mutationOptions: updateConfigMutation(),
    invalidates: [getConfigQueryKey()],
    onSuccess: refresh,
  });
  const paused = status.phase === "paused";
  const askUpload = () => {
    const seen = status.unsent_seen;
    void confirm({
      title: t("transfers.upload"),
      message: t("transfers.uploadConfirm", {
        count: status.unsent_films,
        size: formatFileSize(status.unsent_size),
      }),
      confirmLabel: t("transfers.upload"),
      danger: false,
    }).then((ok) => {
      if (ok) upload.mutate({ body: { seen } });
    });
  };
  const askRelocate = () => {
    const seen = left.data?.seen ?? "";
    void confirm({
      title: t("fetchFolder.moveTitle"),
      message: t("fetchFolder.moveConfirm", {
        count: left.data?.films ?? 0,
        size: formatFileSize(left.data?.size ?? 0),
        places: (left.data?.places ?? []).join(", "),
        folder: status.fetch_folder,
      }),
      confirmLabel: t("fetchFolder.move"),
      danger: false,
    }).then((ok) => {
      if (ok) relocate.mutate({ body: { seen } });
    });
  };
  const askMoveCloud = () => {
    const films = cloudLeft.data?.films ?? 0;
    const seen = cloudLeft.data?.seen ?? "";
    void confirm({
      title: t("cloudFolder.moveTitle"),
      message: t("cloudFolder.moveConfirm", { count: films, folder: status.cloud_folder }),
      confirmLabel: t("fetchFolder.move"),
      danger: false,
    }).then((ok) => {
      if (ok) moveCloud.mutate({ body: { seen } });
    });
  };
  return (
    <Paper withBorder radius="md" p="md" style={{ flexShrink: 0 }}>
      <Stack gap="sm">
        <Group justify="space-between" align="flex-start" gap="sm" wrap="wrap">
          <Stack gap={2} style={{ flex: "1 1 18rem", minWidth: 0 }}>
            <Title order={4}>{t("transfers.title")}</Title>
            <Text size="sm" c="dimmed">
              {t("transfers.hint")}
            </Text>
          </Stack>
          <Group gap="xs" style={{ flexShrink: 0, maxWidth: "100%" }}>
            <Button
              size="sm"
              variant="default"
              leftSection={<IconCloudUpload size={16} />}
              loading={upload.isPending}
              disabled={status.unsent_films === 0}
              onClick={askUpload}
            >
              {t("transfers.upload")}
            </Button>
            {paused ? (
              <Button
                size="sm"
                leftSection={<IconPlayerPlay size={16} />}
                loading={resume.isPending}
                onClick={() => resume.mutate({})}
              >
                {t("repack.resume")}
              </Button>
            ) : (
              <Button
                size="sm"
                variant="default"
                leftSection={<IconPlayerPause size={16} />}
                loading={pause.isPending}
                onClick={() => pause.mutate({})}
              >
                {t("repack.pause")}
              </Button>
            )}
          </Group>
        </Group>
        <Text size="sm" data-testid="cloud115-transfer-line">
          <StatusLine status={status} />
        </Text>
        {paused && status.stopped != null && (
          <Alert color={toneColor("warning")} variant="light">
            {t(`repack.stopped.${status.stopped}`)}
            {status.error != null && status.error !== "" && ` (${status.error})`}
          </Alert>
        )}
        <Switch
          size="sm"
          label={t("transfers.auto")}
          checked={status.upload_discards}
          disabled={auto.isPending}
          onChange={(event) =>
            auto.mutate({ body: { cloud115: { upload_discards: event.currentTarget.checked } } })
          }
        />
        <Group gap="xs">
          <Text size="sm" style={{ overflowWrap: "anywhere" }}>
            {status.fetch_folder === ""
              ? t("fetchFolder.unset")
              : t("fetchFolder.now", { folder: status.fetch_folder })}
          </Text>
          {status.fetch_folder === "" ? (
            <Button size="xs" onClick={() => setChoosing("fetch")}>
              {t("fetchFolder.choose")}
            </Button>
          ) : (
            <Button size="compact-xs" variant="light" onClick={() => setChoosing("fetch")}>
              {t("fetchFolder.change")}
            </Button>
          )}
        </Group>
        <Staying
          left={left.data}
          message="fetchFolder.staying"
          moving={relocate.isPending}
          onMove={askRelocate}
        />
        <Group gap="xs">
          <Text size="sm" style={{ overflowWrap: "anywhere" }}>
            {t("cloudFolder.now", { folder: status.cloud_folder })}
          </Text>
          <Button size="compact-xs" variant="light" onClick={() => setChoosing("cloud")}>
            {t("fetchFolder.change")}
          </Button>
        </Group>
        <Staying
          left={cloudLeft.data}
          message="cloudFolder.staying"
          moving={moveCloud.isPending}
          onMove={askMoveCloud}
        />
      </Stack>
      {choosing === "fetch" && (
        <FetchFolderModal folder={status.fetch_folder} onClose={() => setChoosing(null)} />
      )}
      {choosing === "cloud" && (
        <CloudFolderModal folder={status.cloud_folder} onClose={() => setChoosing(null)} />
      )}
    </Paper>
  );
}

/** 换过文件夹, 有影片留在原处. */
function Staying({
  left,
  message,
  moving,
  onMove,
}: {
  left: Cloud115LeftBehind | undefined;
  message: "fetchFolder.staying" | "cloudFolder.staying";
  moving: boolean;
  onMove: () => void;
}) {
  const { t } = useTranslation("cloud115");
  if (left === undefined || left.films === 0) return null;
  return (
    <Group gap="xs">
      <Text size="sm" style={{ overflowWrap: "anywhere" }}>
        {t(message, {
          count: left.films,
          size: formatFileSize(left.size),
          places: left.places.join(", "),
        })}
      </Text>
      <Button size="compact-xs" variant="light" loading={moving} onClick={onMove}>
        {t("fetchFolder.move")}
      </Button>
    </Group>
  );
}

function StatusLine({ status }: { status: Cloud115JobsStatus }) {
  const { t } = useTranslation("cloud115");
  const rate = (value: number) => t("repack.rate", { size: formatFileSize(value) });
  const todo = (status.counts.pending ?? 0) + (status.counts.working ?? 0);
  const parts = [t(`transfers.phase.${status.phase}`)];
  if (status.phase === "working") {
    parts.push(t("repack.down", { rate: rate(status.download_rate) }));
    parts.push(t("repack.up", { rate: rate(status.upload_rate) }));
  }
  if (todo > 0) parts.push(t("transfers.todo", { count: todo }));
  if (status.unsent_films > 0)
    parts.push(
      t("transfers.unsent", {
        count: status.unsent_films,
        size: formatFileSize(status.unsent_size),
      }),
    );
  return parts.join(" · ");
}
