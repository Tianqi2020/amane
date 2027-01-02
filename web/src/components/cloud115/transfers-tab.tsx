// (fork) 「115 网盘 › 传输」: 弃置包上传、取回本机等每一件做到哪, 有问题的在这里重试或取消.
import {
  Badge,
  Button,
  Center,
  Checkbox,
  Group,
  Loader,
  Stack,
  Table,
  Text,
  Tooltip,
} from "@mantine/core";
import {
  IconArrowsExchange,
  IconBan,
  IconCheck,
  IconCloudDownload,
  IconRefreshAlert,
  IconRefresh,
} from "@tabler/icons-react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { cloud115JobsOptions } from "@/client/@tanstack/react-query.gen";
import type { Cloud115JobItem, Cloud115JobSortField, Cloud115JobStatus } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListToolbar } from "@/components/common/list-toolbar";
import { OriginLink } from "@/components/common/origin-link";
import { SelectionBar } from "@/components/common/selection-bar";
import { SortableTh } from "@/components/common/sortable-th";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { confirm } from "@/lib/confirm";
import { CLOUD115_JOB_STATUSES } from "@/lib/exhaustive-maps";
import { toneColor, type StatusTone } from "@/lib/ui-colors";
import { useRawSearchValue, useSearchUpdater, useUrlPage, useUrlSort } from "@/lib/url-state";
import { formatFileSize } from "@/lib/utils";
import { formatTime } from "./format";
import { StagingOrphans } from "./staging-orphans";
import { QueryError } from "@/components/common/query-error";
import { TransfersCard } from "./transfers-card";
import { transferPoll, useTransferActions, useTransferStatus } from "./use-transfers";

const PAGE_SIZE = 50;
const NOTHING: ReadonlySet<number> = new Set();
const SORT_FIELDS = [
  "number",
  "kind",
  "status",
  "size",
  "updated_at",
  "place", // (fork)
] as const satisfies readonly Cloud115JobSortField[];
const VIEWS = ["all", ...CLOUD115_JOB_STATUSES] as const;

const TONE: Record<Cloud115JobStatus, StatusTone> = {
  pending: "neutral",
  working: "progress",
  waiting: "warning",
  problem: "danger",
  done: "success",
  canceled: "neutral",
};

const idsOf = (jobs: Cloud115JobItem[]) => jobs.map((job) => job.id);

export function Cloud115TransfersTab() {
  const { t } = useTranslation("cloud115");
  const narrow = useNarrowViewport();
  const patch = useSearchUpdater();
  const status = useTransferStatus();
  const { retry, cancel } = useTransferActions();
  const [page, setPage] = useUrlPage();
  const rawView = useRawSearchValue("job");
  const view = CLOUD115_JOB_STATUSES.find((item) => item === rawView);
  const sort = useUrlSort(SORT_FIELDS);
  // 勾选只对当时看着的那一页有效
  const shown = [page, view, sort.sortBy, sort.order].join("\n");
  const [selection, setSelection] = useState({ shown, ids: NOTHING });
  const chosen = selection.shown === shown ? selection.ids : NOTHING;
  const counts = status.data?.counts ?? {};
  const query = useQuery({
    ...cloud115JobsOptions({
      query: {
        status: view === undefined ? undefined : [view],
        sort: sort.sortBy,
        order: sort.order,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
    refetchInterval: transferPoll(counts),
  });

  if (status.error)
    return <QueryError error={status.error} onRetry={() => void status.refetch()} />;
  if (!status.data)
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  const items = query.data?.items ?? [];
  const total = query.data?.total ?? 0;
  const picked = items.filter((job) => chosen.has(job.id));
  const again = picked.filter((job) => job.can_retry);
  const stoppable = picked.filter((job) => job.can_cancel);
  const everything = Object.values(counts).reduce((sum, count) => sum + count, 0);

  return (
    <Stack gap="md" style={{ height: "100%", minHeight: narrow ? "60rem" : "38rem" }}>
      <TransfersCard status={status.data} />
      <StagingOrphans />
      <TabToolbar
        start={
          <EnumToggle
            options={VIEWS}
            value={view ?? "all"}
            onChange={(next) => patch({ job: next === "all" ? undefined : next, page: undefined })}
            getLabel={(option) =>
              option === "all"
                ? `${t("repack.all")} ${everything}`
                : `${t(`transfers.status.${option}`)} ${counts[option] ?? 0}`
            }
            ariaLabel={t("repack.statusLabel")}
          />
        }
      />
      {query.isLoading && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {query.error && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {query.data && total === 0 && (
        <EmptyState
          variant={view !== undefined ? "filtered" : "empty"}
          message={view !== undefined ? undefined : t("transfers.empty")}
          onClearFilters={() => patch({ job: undefined, page: undefined })}
        />
      )}
      {query.data && total > 0 && (
        <ListToolbar
          totalPages={Math.max(1, Math.ceil(total / PAGE_SIZE))}
          page={page}
          onChange={setPage}
          header={
            <SelectionBar count={picked.length}>
              <Button
                size="xs"
                variant="light"
                leftSection={<IconRefresh size={14} />}
                loading={retry.isPending}
                disabled={again.length === 0}
                onClick={() => retry.mutate({ body: { ids: idsOf(again) } })}
              >
                {t("repack.retry")}
              </Button>
              <Button
                size="xs"
                variant="light"
                color={toneColor("neutral")}
                leftSection={<IconBan size={14} />}
                loading={cancel.isPending}
                disabled={stoppable.length === 0}
                onClick={() => cancel.mutate({ body: { ids: idsOf(stoppable) } })}
              >
                {t("transfers.cancel")}
              </Button>
            </SelectionBar>
          }
        >
          <Table.ScrollContainer minWidth={960}>
            <Table verticalSpacing="xs">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th w={36}>
                    <Checkbox
                      size="xs"
                      aria-label={t("repack.selectPage")}
                      checked={picked.length === items.length}
                      indeterminate={picked.length > 0 && picked.length < items.length}
                      onChange={(event) =>
                        setSelection({
                          shown,
                          ids: new Set(event.currentTarget.checked ? idsOf(items) : []),
                        })
                      }
                    />
                  </Table.Th>
                  <SortableTh field="number" label={t("files.number")} {...sort} />
                  <SortableTh field="kind" label={t("transfers.what")} {...sort} />
                  <SortableTh field="status" label={t("repack.statusLabel")} {...sort} />
                  <SortableTh field="size" label={t("files.size")} {...sort} ta="right" />
                  <SortableTh field="place" label={t("transfers.place")} {...sort} />
                  <SortableTh field="updated_at" label={t("repack.updated")} {...sort} />
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {items.map((job) => (
                  <JobRow
                    key={job.id}
                    job={job}
                    chosen={chosen.has(job.id)}
                    onChoose={(on) => {
                      const next = new Set(chosen);
                      if (on) next.add(job.id);
                      else next.delete(job.id);
                      setSelection({ shown, ids: next });
                    }}
                    onRetry={() => retry.mutate({ body: { ids: [job.id] } })}
                    onCancel={() => cancel.mutate({ body: { ids: [job.id] } })}
                  />
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </ListToolbar>
      )}
    </Stack>
  );
}

function JobRow({
  job,
  chosen,
  onChoose,
  onRetry,
  onCancel,
}: {
  job: Cloud115JobItem;
  chosen: boolean;
  onChoose: (on: boolean) => void;
  onRetry: () => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation("cloud115");
  const { anotherPost, accept, replaceOld, fetchCloud } = useTransferActions();
  const target = { path: { job_id: job.id } };
  const askReplaceOld = async () => {
    const ok = await confirm({
      title: t("cloudDownload.replaceOld"),
      message: t("cloudDownload.replaceOldConfirm", {
        count: job.old_tasks.length,
        names: job.old_tasks.join(", "),
      }),
      confirmLabel: t("cloudDownload.replaceOld"),
      danger: true,
    });
    if (ok) replaceOld.mutate({ ...target, body: { token: job.old_tasks_token } });
  };
  // 两样都接着改 115 账号: 先问
  const askThen = async (title: string, message: string, go: () => void) => {
    if (await confirm({ title, message, confirmLabel: title, danger: false })) go();
  };
  return (
    <Table.Tr>
      <Table.Td>
        <Checkbox
          size="xs"
          aria-label={t("repack.select", { name: job.number })}
          checked={chosen}
          onChange={(event) => onChoose(event.currentTarget.checked)}
        />
      </Table.Td>
      <Table.Td style={{ whiteSpace: "nowrap" }}>
        {job.metadata_id != null ? (
          <OriginLink kind="meta" id={job.metadata_id}>
            <Text size="sm">{job.number}</Text>
          </OriginLink>
        ) : (
          <Text size="sm">{job.number}</Text>
        )}
      </Table.Td>
      <Table.Td>
        <Text size="sm">{t(`transfers.kind.${job.kind}`)}</Text>
        <Text size="xs" c="dimmed">
          {job.version}
        </Text>
        {job.post != null && (
          <Tooltip
            label={job.post}
            multiline
            maw={360}
            events={{ hover: true, focus: true, touch: true }}
          >
            <Text size="xs" c="dimmed" lineClamp={2} maw={320}>
              {job.post}
            </Text>
          </Tooltip>
        )}
      </Table.Td>
      <Table.Td>
        <JobState job={job} />
      </Table.Td>
      <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
        {job.size > 0 ? formatFileSize(job.size) : ""}
      </Table.Td>
      <Table.Td>
        {job.places.map((place) => (
          <Text key={place} size="xs" style={{ overflowWrap: "anywhere" }}>
            {place}
          </Text>
        ))}
      </Table.Td>
      <Table.Td style={{ whiteSpace: "nowrap" }}>
        <Text size="xs">{formatTime(job.updated_at)}</Text>
      </Table.Td>
      <Table.Td>
        <Group gap={4} wrap="nowrap" justify="flex-end">
          {job.can_accept && (
            <HintedActionIcon
              variant="subtle"
              label={t("cloudDownload.accept")}
              onClick={() =>
                void askThen(
                  t("cloudDownload.accept"),
                  t("cloudDownload.acceptConfirm", { name: job.number }),
                  () => accept.mutate(target),
                )
              }
            >
              <IconCheck size={16} />
            </HintedActionIcon>
          )}
          {job.can_replace_old && (
            <HintedActionIcon
              variant="subtle"
              label={t("cloudDownload.replaceOld")}
              onClick={() => void askReplaceOld()}
            >
              <IconRefreshAlert size={16} />
            </HintedActionIcon>
          )}
          {job.can_change_post && (
            <HintedActionIcon
              variant="subtle"
              label={t("cloudDownload.anotherPost")}
              onClick={() =>
                void askThen(
                  t("cloudDownload.anotherPost"),
                  t("cloudDownload.anotherPostConfirm", { name: job.number }),
                  () => anotherPost.mutate(target),
                )
              }
            >
              <IconArrowsExchange size={16} />
            </HintedActionIcon>
          )}
          {job.can_fetch && (
            <HintedActionIcon
              variant="subtle"
              label={t("fetch.action")}
              onClick={() => fetchCloud.mutate(target)}
            >
              <IconCloudDownload size={16} />
            </HintedActionIcon>
          )}
          {job.can_retry && (
            <HintedActionIcon variant="subtle" label={t("repack.retry")} onClick={onRetry}>
              <IconRefresh size={16} />
            </HintedActionIcon>
          )}
          {job.can_cancel && (
            <HintedActionIcon variant="subtle" label={t("transfers.cancel")} onClick={onCancel}>
              <IconBan size={16} />
            </HintedActionIcon>
          )}
        </Group>
      </Table.Td>
    </Table.Tr>
  );
}

/** 状态、进度与停下的原因. */
export function JobState({ job }: { job: Cloud115JobItem }) {
  const { t } = useTranslation("cloud115");
  const facts: string[] = [];
  const downloading = job.status === "waiting" && job.problem === "cloud_running";
  if (job.moved != null && job.size > 0)
    facts.push(
      t("transfers.moved", {
        moved: formatFileSize(Math.min(job.moved, job.size)),
        size: formatFileSize(job.size),
      }),
    );
  const rate = Math.max(job.download_rate ?? 0, job.upload_rate ?? 0);
  if (rate > 0) facts.push(t("repack.rate", { size: formatFileSize(rate) }));
  if (job.status === "waiting" && !downloading && job.wait_until != null)
    facts.push(t("transfers.waitUntil", { time: formatTime(job.wait_until) }));
  return (
    <Stack gap={2}>
      <Badge
        size="sm"
        variant="light"
        color={toneColor(downloading ? "progress" : TONE[job.status])}
      >
        {t(downloading ? "cloudDownload.stage.running" : `transfers.status.${job.status}`)}
      </Badge>
      {facts.length > 0 && <Text size="xs">{facts.join(" · ")}</Text>}
      {job.problem != null && !downloading && (
        <Text size="xs">{t(`transfers.problem.${job.problem}`)}</Text>
      )}
      {job.detail != null && (
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {job.detail}
        </Text>
      )}
    </Stack>
  );
}
