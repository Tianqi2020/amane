// (fork) 转码的开关: 现在在做什么、做到哪了、一共省了多少、文件放在哪.
import { Alert, Button, Group, Paper, Progress, Stack, Text, Title } from "@mantine/core";
import { IconPlayerPause, IconPlayerPlay } from "@tabler/icons-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { TranscodeProgress, TranscodeStatusResponse } from "@/client/types.gen";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { TranscodeFolderModal, type TranscodeFolder } from "./folder-modal";
import { percentOf } from "./format";
import { useTranscodeActions } from "./use-transcode";

export function TranscodeStatusCard({ status }: { status: TranscodeStatusResponse }) {
  const { t } = useTranslation("transcode");
  const { pause, resume } = useTranscodeActions();
  const [choosing, setChoosing] = useState<TranscodeFolder | null>(null);
  const paused = status.phase === "paused";
  return (
    <Paper withBorder radius="md" p="md" style={{ flexShrink: 0 }}>
      <Stack gap="sm">
        <Group justify="space-between" align="flex-start" gap="sm" wrap="wrap">
          <Stack gap={2} style={{ flex: "1 1 18rem", minWidth: 0 }}>
            <Title order={4}>{t("card.title")}</Title>
            <Text size="sm" c="dimmed">
              {t("card.hint")}
            </Text>
          </Stack>
          {paused ? (
            <Button
              size="sm"
              leftSection={<IconPlayerPlay size={16} />}
              loading={resume.isPending}
              onClick={() => resume.mutate({})}
            >
              {t("card.resume")}
            </Button>
          ) : (
            <Button
              size="sm"
              variant="default"
              leftSection={<IconPlayerPause size={16} />}
              loading={pause.isPending}
              onClick={() => pause.mutate({})}
            >
              {t("card.pause")}
            </Button>
          )}
        </Group>
        <Text size="sm" fw={500} data-testid="transcode-line">
          <StatusLine status={status} />
        </Text>
        {status.progress != null && <Working progress={status.progress} />}
        {paused && status.stopped != null && (
          <Alert color={toneColor("warning")} variant="light">
            {t("card.stopped", { reason: t(`stopped.${status.stopped}`) })}
            {status.error != null && status.error !== "" && ` (${status.error})`}
          </Alert>
        )}
        <Folder which="output_folder" folder={status.output_folder} onChoose={setChoosing} />
        <Folder which="replaced_folder" folder={status.replaced_folder} onChoose={setChoosing} />
        <Folder which="source_folder" folder={status.source_folder} onChoose={setChoosing} />
      </Stack>
      {choosing !== null && (
        <TranscodeFolderModal
          which={choosing}
          folder={status[choosing]}
          onClose={() => setChoosing(null)}
        />
      )}
    </Paper>
  );
}

function StatusLine({ status }: { status: TranscodeStatusResponse }) {
  const { t } = useTranslation("transcode");
  const { counts } = status;
  const todo = (counts.pending ?? 0) + (counts.working ?? 0) + (counts.waiting ?? 0);
  const parts = [t(`phase.${status.phase}`)];
  if (todo > 0) parts.push(t("card.todo", { count: todo }));
  if ((counts.problem ?? 0) > 0) parts.push(t("card.problems", { count: counts.problem }));
  if (status.replaceable > 0) parts.push(t("card.replaceable", { count: status.replaceable }));
  if (status.near_source > 0) parts.push(t("card.nearSource", { count: status.near_source }));
  if ((counts.done ?? 0) > 0)
    parts.push(
      t("card.saved", {
        count: counts.done,
        before: formatFileSize(status.source_size),
        after: formatFileSize(status.output_size),
        percent: percentOf(status.output_size, status.source_size) ?? 0,
      }),
    );
  return parts.join(" · ");
}

/** 正在做的一件: 哪一步、做了百分之几、每秒多少帧、还要多久. */
export function useProgressText(): (progress: TranscodeProgress) => string {
  const { t } = useTranslation("transcode");
  return ({ stage, done, total, fps }) => {
    const parts = [t(`stage.${stage}`)];
    if (stage === "sampling" && done > 0) parts.push(t("card.trials", { count: done }));
    if (total > 0) parts.push(`${Math.min(100, Math.floor((done / total) * 100))}%`);
    if (fps > 0) {
      parts.push(t("card.speed", { value: Math.round(fps) }));
      const minutes = Math.ceil((total - done) / fps / 60);
      if (total > done) parts.push(t("card.left", { count: minutes }));
    }
    return parts.join(" · ");
  };
}

function Working({ progress }: { progress: TranscodeProgress }) {
  const text = useProgressText();
  return (
    <Stack gap={4}>
      <Text size="sm" style={{ overflowWrap: "anywhere" }}>
        {progress.name !== "" && `${progress.name}: `}
        {text(progress)}
      </Text>
      <Progress
        size="sm"
        value={progress.total > 0 ? Math.min(100, (progress.done / progress.total) * 100) : 0}
        aria-label={text(progress)}
      />
    </Stack>
  );
}

function Folder({
  which,
  folder,
  onChoose,
}: {
  which: TranscodeFolder;
  folder: string;
  onChoose: (which: TranscodeFolder) => void;
}) {
  const { t } = useTranslation("transcode");
  return (
    <Group gap="xs">
      <Text size="sm" style={{ overflowWrap: "anywhere" }}>
        {folder === "" ? t(`folder.${which}.unset`) : t(`folder.${which}.now`, { folder })}
      </Text>
      {folder === "" ? (
        <Button
          size="xs"
          variant={which === "output_folder" ? "filled" : "light"}
          onClick={() => onChoose(which)}
        >
          {t("folder.choose")}
        </Button>
      ) : (
        <Button size="compact-xs" variant="light" onClick={() => onChoose(which)}>
          {t("folder.change")}
        </Button>
      )}
    </Group>
  );
}
