// (fork) 任务页顶上的一栏: 115 的传输与后台重新打包不排在任务队列里, 在做、停下或有问题时在这里报一声.
// 处理都在 115 网盘 › 传输与打包, 这里只说到哪了.
import { Badge, Group, Paper, Stack, Text } from "@mantine/core";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import type { Cloud115JobsStatus, Cloud115RepackStatus } from "@/client/types.gen";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { useRepackStatus } from "./use-repack";
import { useTransferStatus } from "./use-transfers";

export function Cloud115TasksSummary() {
  const { data: transfers } = useTransferStatus();
  const { data: repack } = useRepackStatus();
  const showTransfers = transfers !== undefined && transfersMatter(transfers);
  const showRepack = repack !== undefined && repackMatters(repack);
  if (!showTransfers && !showRepack) return null;
  return (
    <Paper withBorder radius="md" px="md" py="xs" style={{ flexShrink: 0 }}>
      <Stack gap={6} data-testid="tasks-cloud115">
        {showTransfers && <TransfersRow status={transfers} />}
        {showRepack && <RepackRow status={repack} />}
      </Stack>
    </Paper>
  );
}

const todoOf = (status: Cloud115JobsStatus) =>
  (status.counts.pending ?? 0) + (status.counts.working ?? 0) + (status.counts.waiting ?? 0);

/** 没有要传的、也没出问题时不占地方; 没登录 115 的人看不到这一栏. */
export function transfersMatter(status: Cloud115JobsStatus): boolean {
  return todoOf(status) > 0 || (status.counts.problem ?? 0) > 0;
}

/** 从没开过的不报; 自己停下的 (`stopped`) 要报, 免得以为还在做. */
export function repackMatters(status: Cloud115RepackStatus): boolean {
  return status.running || status.stopped != null || (status.counts.problem ?? 0) > 0;
}

function TransfersRow({ status }: { status: Cloud115JobsStatus }) {
  const { t } = useTranslation("cloud115");
  const speed = useSpeed(status);
  const parts = [
    status.stopped == null
      ? t(`transfers.phase.${status.phase}`)
      : t(`repack.stopped.${status.stopped}`),
    ...(status.phase === "working" ? speed : []),
  ];
  if (todoOf(status) > 0) parts.push(t("transfers.todo", { count: todoOf(status) }));
  return (
    <Row
      tab="transfers"
      title={t("transfers.title")}
      text={parts.join(" · ")}
      stopped={status.stopped != null}
      problems={status.counts.problem ?? 0}
    />
  );
}

function RepackRow({ status }: { status: Cloud115RepackStatus }) {
  const { t } = useTranslation("cloud115");
  const speed = useSpeed(status);
  const phase = status.running && status.phase === "off" ? "starting" : status.phase;
  const parts = [
    !status.running && status.stopped != null
      ? t(`repack.stopped.${status.stopped}`)
      : t(`repack.phase.${phase}`),
    ...(phase === "working" || phase === "yielding" ? speed : []),
  ];
  return (
    <Row
      tab="originals"
      title={t("repack.title")}
      text={parts.join(" · ")}
      stopped={!status.running && status.stopped != null && status.stopped !== "trial_done"}
      problems={status.counts.problem ?? 0}
    />
  );
}

function useSpeed(status: { download_rate: number; upload_rate: number }): string[] {
  const { t } = useTranslation("cloud115");
  const rate = (value: number) => t("repack.rate", { size: formatFileSize(value) });
  return [
    t("repack.down", { rate: rate(status.download_rate) }),
    t("repack.up", { rate: rate(status.upload_rate) }),
  ];
}

function Row({
  tab,
  title,
  text,
  stopped,
  problems,
}: {
  tab: "transfers" | "originals";
  title: string;
  text: string;
  stopped: boolean;
  problems: number;
}) {
  const { t } = useTranslation("cloud115");
  return (
    <Group gap="sm" wrap="wrap">
      <Text
        size="sm"
        fw={600}
        c="var(--mantine-color-anchor)"
        style={{ textDecoration: "none" }}
        renderRoot={(props) => <Link to="/cloud115" search={{ tab }} {...props} />}
      >
        {`${t("title")} · ${title}`}
      </Text>
      <Text size="sm" c={stopped ? toneColor("warning") : "dimmed"} style={{ minWidth: 0 }}>
        {text}
      </Text>
      {problems > 0 && (
        <Badge size="sm" variant="light" color={toneColor("danger")}>
          {`${t("transfers.status.problem")} ${problems}`}
        </Badge>
      )}
    </Group>
  );
}
