// (fork) 下载列表里的一部片和 115: 交给 115 云下载, 到了哪一步, 115 上已有的直接取回.
import { Anchor, Badge, Button, Group, Text } from "@mantine/core";
import { IconCloudDownload, IconCloudUp } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import type { Cloud115JobItem, DownloadItem } from "@/client/types.gen";
import { confirm } from "@/lib/confirm";
import { toneColor, type StatusTone } from "@/lib/ui-colors";
import { FetchButton } from "./fetch-modal";
import { useTransferActions } from "./use-transfers";

/** 有链接, 115 上还没有, 也没交过的. */
export const canHandOver = (item: DownloadItem) =>
  item.status === "active" &&
  item.state === "has_links" &&
  item.on_cloud115 !== true &&
  item.transfer == null;

type Stage = "running" | "stored" | "fetching" | "fetched" | "problem";

const TONE: Record<Stage, StatusTone> = {
  running: "progress",
  stored: "success",
  fetching: "progress",
  fetched: "success",
  problem: "danger",
};

function stageOf(job: Cloud115JobItem): Stage {
  if (job.status === "problem") return "problem";
  if (job.kind === "cloud") return job.status === "done" ? "stored" : "running";
  return job.status === "done" ? "fetched" : "fetching";
}

export function HandOverButton({ numbers }: { numbers: string[] }) {
  const { t } = useTranslation("cloud115");
  const { download } = useTransferActions();
  const ask = () => {
    void confirm({
      title: t("cloudDownload.action"),
      message: t("cloudDownload.confirm", { count: numbers.length }),
      confirmLabel: t("cloudDownload.action"),
      danger: false,
    }).then((ok) => {
      if (ok) download.mutate({ body: { numbers } });
    });
  };
  return (
    <Button
      size="xs"
      variant="light"
      leftSection={<IconCloudUp size={14} />}
      loading={download.isPending}
      onClick={ask}
    >
      {t("cloudDownload.all", { count: numbers.length })}
    </Button>
  );
}

export function DownloadCloud({ item }: { item: DownloadItem }) {
  const { t } = useTranslation("cloud115");
  const { download, fetchCloud } = useTransferActions();
  const job = item.transfer;
  const askHandOver = () => {
    void confirm({
      title: t("cloudDownload.action"),
      message: t("cloudDownload.confirm", { count: 1 }),
      confirmLabel: t("cloudDownload.action"),
      danger: false,
    }).then((ok) => {
      if (ok) download.mutate({ body: { numbers: [item.number] } });
    });
  };
  if (job != null) {
    const stage = stageOf(job);
    const percent =
      stage === "running" && job.percent != null ? ` ${Math.floor(job.percent)}%` : "";
    return (
      <>
        <Group gap={6} wrap="wrap">
          <Badge size="sm" variant="light" color={toneColor(TONE[stage])}>
            {`${t(`cloudDownload.stage.${stage}`)}${percent}`}
          </Badge>
          {job.can_fetch && (
            <Button
              size="compact-xs"
              variant="light"
              leftSection={<IconCloudDownload size={12} />}
              loading={fetchCloud.isPending}
              onClick={() => fetchCloud.mutate({ path: { job_id: job.id } })}
            >
              {t("fetch.action")}
            </Button>
          )}
          <Anchor
            size="xs"
            renderRoot={(props) => <Link to="/cloud115" search={{ tab: "transfers" }} {...props} />}
          >
            {t("cloudDownload.details")}
          </Anchor>
        </Group>
        {job.problem != null && stage === "problem" && (
          <Text size="xs">{t(`transfers.problem.${job.problem}`)}</Text>
        )}
      </>
    );
  }
  if (item.status !== "active") return null;
  if (item.on_cloud115 === true)
    return (
      <Group gap={6} wrap="nowrap">
        <Badge size="sm" variant="light" color={toneColor("success")}>
          {t("fetch.onCloud")}
        </Badge>
        <FetchButton number={item.number} compact />
      </Group>
    );
  if (!canHandOver(item)) return null;
  return (
    <Button
      size="compact-xs"
      variant="light"
      leftSection={<IconCloudUp size={12} />}
      loading={download.isPending}
      onClick={askHandOver}
    >
      {t("cloudDownload.action")}
    </Button>
  );
}
