// (fork) 「转码 › 队列」: 每一件做到哪, 有问题的在这里重试、从头转或取消.
import { Button, Center, Loader, Stack, TextInput } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import {
  IconArrowBackUp,
  IconBan,
  IconPlayerTrackNext,
  IconRefresh,
  IconSearch,
} from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { TranscodeItem, TranscodeStatusResponse } from "@/client/types.gen";
import { QueryError } from "@/components/cloud115/query-error";
import { EnumToggle } from "@/components/common/enum-toggle";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { TRANSCODE_STATUSES } from "@/lib/exhaustive-maps";
import { toneColor } from "@/lib/ui-colors";
import { useRawSearchValue, useSearchUpdater } from "@/lib/url-state";
import { JobList } from "./job-list";
import { useAskFirst } from "./job-table";
import { TranscodeStatusCard } from "./status-card";
import { useTranscodeActions, useTranscodeStatus } from "./use-transcode";

const VIEWS = ["all", ...TRANSCODE_STATUSES] as const;

export function TranscodeQueueTab() {
  const { t } = useTranslation("transcode");
  const narrow = useNarrowViewport();
  const patch = useSearchUpdater();
  const status = useTranscodeStatus();
  const rawView = useRawSearchValue("status");
  const rawNumber = useRawSearchValue("q");
  const view = TRANSCODE_STATUSES.find((item) => item === rawView);
  const typed = typeof rawNumber === "string" ? rawNumber : "";
  const [number] = useDebouncedValue(typed.trim(), 300);

  if (status.error)
    return <QueryError error={status.error} onRetry={() => void status.refetch()} />;
  if (!status.data)
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  const { data } = status;
  const everything = Object.values(data.counts).reduce((sum, count) => sum + count, 0);
  return (
    <Stack gap="md" style={{ height: "100%", minHeight: narrow ? "60rem" : "38rem" }}>
      <TranscodeStatusCard status={data} />
      <TabToolbar
        start={
          <EnumToggle
            options={VIEWS}
            value={view ?? "all"}
            onChange={(next) =>
              patch({ status: next === "all" ? undefined : next, page: undefined })
            }
            getLabel={(option) =>
              option === "all"
                ? `${t("list.all")} ${everything}`
                : `${t(`status.${option}`)} ${data.counts[option] ?? 0}`
            }
            ariaLabel={t("table.status")}
          />
        }
        end={
          <TextInput
            size="sm"
            w={180}
            leftSection={<IconSearch size={14} />}
            placeholder={t("list.number")}
            aria-label={t("list.number")}
            value={typed}
            onChange={(event) =>
              patch({ q: event.currentTarget.value || undefined, page: undefined })
            }
          />
        }
      />
      <JobList
        status={data}
        query={{
          status: view === undefined ? undefined : [view],
          number: number === "" ? undefined : number,
        }}
        filtered={view !== undefined || number !== ""}
        onClearFilters={() => patch({ status: undefined, q: undefined, page: undefined })}
        empty={t("list.empty")}
        actions={(picked) => <QueueActions picked={picked} status={data} />}
      />
    </Stack>
  );
}

function QueueActions({
  picked,
  status,
}: {
  picked: TranscodeItem[];
  status: TranscodeStatusResponse;
}) {
  const { t } = useTranslation("transcode");
  const { retry } = useTranscodeActions();
  const ask = useAskFirst(status);
  const skipped = picked.filter((job) => job.status === "skipped");
  const again = picked.filter((job) => job.can_retry && job.status !== "skipped");
  const restartable = picked.filter((job) => job.can_restart);
  const stoppable = picked.filter((job) => job.can_cancel);
  const idsOf = (jobs: TranscodeItem[]) => jobs.map((job) => job.id);
  return (
    <>
      <Button
        size="xs"
        variant="light"
        leftSection={<IconRefresh size={14} />}
        loading={retry.isPending}
        disabled={again.length === 0}
        onClick={() => retry.mutate({ body: { ids: idsOf(again) } })}
      >
        {t("actions.retry")}
      </Button>
      <Button
        size="xs"
        variant="light"
        leftSection={<IconPlayerTrackNext size={14} />}
        loading={retry.isPending}
        disabled={skipped.length === 0}
        onClick={() => retry.mutate({ body: { ids: idsOf(skipped), anyway: true } })}
      >
        {t("actions.anyway")}
      </Button>
      <Button
        size="xs"
        variant="light"
        leftSection={<IconArrowBackUp size={14} />}
        disabled={restartable.length === 0}
        onClick={() => ask.restart(restartable)}
      >
        {t("actions.restart")}
      </Button>
      <Button
        size="xs"
        variant="light"
        color={toneColor("neutral")}
        leftSection={<IconBan size={14} />}
        disabled={stoppable.length === 0}
        onClick={() => ask.cancel(stoppable)}
      >
        {t("actions.cancel")}
      </Button>
    </>
  );
}
