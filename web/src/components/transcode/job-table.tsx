// (fork) 转码的一张表: 每件转前转后的大小与画质分、和片库现有的比、能做的操作. 队列与替换两页共用.
import { Badge, Checkbox, Group, Stack, Table, Text, Tooltip } from "@mantine/core";
import {
  IconArrowBackUp,
  IconArrowBarToUp,
  IconBan,
  IconCloudUpload,
  IconGitCompare,
  IconRefresh,
  IconReplace,
  IconRestore,
  IconTrash,
} from "@tabler/icons-react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import type {
  TranscodeItem,
  TranscodeProgress,
  TranscodeSortField,
  TranscodeStatus,
  TranscodeStatusResponse,
  TranscodeVerdict,
} from "@/client/types.gen";
import { formatLength, formatTime } from "@/components/cloud115/format";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { SortableTh } from "@/components/common/sortable-th";
import { confirm } from "@/lib/confirm";
import type { TableSort } from "@/lib/table-sort";
import { toneColor, type StatusTone } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { FilmName, formatScore, percentOf, pictureFacts, sizeOf } from "./format";
import { useProgressText } from "./status-card";
import { useTranscodeActions } from "./use-transcode";

const STATUS_TONE: Record<TranscodeStatus, StatusTone> = {
  pending: "neutral",
  working: "progress",
  waiting: "warning",
  problem: "danger",
  done: "success",
  canceled: "neutral",
};

const VERDICT_TONE: Record<TranscodeVerdict, StatusTone> = {
  absent: "neutral",
  better: "success",
  smaller: "success",
  original: "success",
  worse: "warning",
  unknown: "warning",
};

export const idsOf = (jobs: readonly TranscodeItem[]) => jobs.map((job) => job.id);

function askFirst(title: string, message: string, go: () => void, danger = false) {
  void confirm({ title, message, confirmLabel: title, danger }).then((ok) => {
    if (ok) go();
  });
}

/** 往真实 115 账号写, 单件与成批都先问. */
export function askUpload(t: TFunction<"transcode">, count: number, go: () => void) {
  askFirst(t("actions.upload"), t("confirm.upload", { count }), go);
}

/** 带确认框的几项操作; 单件与成批共用. */
export function useAskFirst(status: TranscodeStatusResponse) {
  const { t } = useTranslation("transcode");
  const { cancel, retry, replace, restore, drop } = useTranscodeActions();
  return {
    cancel: (jobs: readonly TranscodeItem[]) => {
      const go = () => cancel.mutate({ body: { ids: idsOf(jobs) } });
      if (jobs.some((job) => job.cq != null))
        askFirst(t("actions.cancel"), t("confirm.cancel", { count: jobs.length }), go);
      else go();
    },
    restart: (jobs: readonly TranscodeItem[]) => {
      const go = () => retry.mutate({ body: { ids: idsOf(jobs), restart: true } });
      if (jobs.some((job) => job.cq != null))
        askFirst(t("actions.restart"), t("confirm.restart", { count: jobs.length }), go);
      else go();
    },
    replace: (jobs: readonly TranscodeItem[]) => {
      const worse = jobs.filter((job) => job.verdict === "worse").length;
      const near = jobs.filter((job) => job.near_source).length;
      askFirst(
        t("actions.replace"),
        [
          t("confirm.replace", { count: jobs.length, folder: status.replaced_folder }),
          status.upload_replaced ? t("confirm.replaceUpload") : t("confirm.replaceKeep"),
          worse > 0 ? t("confirm.replaceWorse", { count: worse }) : "",
          near > 0 ? t("confirm.replaceNear", { count: near }) : "",
        ]
          .filter((part) => part !== "")
          .join(" "),
        () => replace.mutate({ body: { ids: idsOf(jobs) } }),
      );
    },
    restore: (jobs: readonly TranscodeItem[]) =>
      askFirst(t("actions.restore"), t("confirm.restore", { count: jobs.length }), () =>
        restore.mutate({ body: { ids: idsOf(jobs) } }),
      ),
    drop: (jobs: readonly TranscodeItem[]) =>
      askFirst(
        t("actions.drop"),
        t("confirm.drop", { count: jobs.length }),
        () => drop.mutate({ body: { ids: idsOf(jobs) } }),
        true,
      ),
  };
}

export function JobTable({
  items,
  status,
  chosen,
  onChoose,
  sort,
}: {
  items: readonly TranscodeItem[];
  status: TranscodeStatusResponse;
  chosen: ReadonlySet<number>;
  onChoose: (ids: ReadonlySet<number>) => void;
  sort: TableSort<TranscodeSortField>;
}) {
  const { t } = useTranslation("transcode");
  const picked = items.filter((job) => chosen.has(job.id)).length;
  return (
    <Table.ScrollContainer minWidth={1080}>
      <Table verticalSpacing="xs">
        <Table.Thead>
          <Table.Tr>
            <Table.Th w={36}>
              <Checkbox
                size="xs"
                aria-label={t("table.selectPage")}
                checked={items.length > 0 && picked === items.length}
                indeterminate={picked > 0 && picked < items.length}
                onChange={(event) =>
                  onChoose(new Set(event.currentTarget.checked ? idsOf(items) : []))
                }
              />
            </Table.Th>
            <SortableTh field="number" label={t("table.film")} {...sort} miw={150} />
            <SortableTh field="status" label={t("table.status")} {...sort} miw={150} />
            <SortableTh field="source_size" label={t("table.original")} {...sort} />
            <SortableTh field="output_size" label={t("table.result")} {...sort} />
            <SortableTh field="verdict" label={t("table.library")} {...sort} miw={170} />
            <Table.Th />
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {items.map((job) => (
            <Table.Tr key={job.id}>
              <Table.Td>
                <Checkbox
                  size="xs"
                  aria-label={t("table.select", { name: job.number ?? job.source })}
                  checked={chosen.has(job.id)}
                  onChange={(event) => {
                    const next = new Set(chosen);
                    if (event.currentTarget.checked) next.add(job.id);
                    else next.delete(job.id);
                    onChoose(next);
                  }}
                />
              </Table.Td>
              <Table.Td maw={280}>
                <FilmName job={job} />
              </Table.Td>
              <Table.Td maw={260}>
                <JobState
                  job={job}
                  progress={status.progress?.job_id === job.id ? status.progress : null}
                />
              </Table.Td>
              <Table.Td>
                <Text size="sm">{formatFileSize(job.source_size)}</Text>
                {job.picture != null && (
                  <Text size="xs" c="dimmed">
                    {pictureFacts(job.picture)} · {formatLength(job.picture.duration)}
                  </Text>
                )}
              </Table.Td>
              <Table.Td>
                <Result job={job} limit={status.remind_size_percent} />
              </Table.Td>
              <Table.Td maw={260}>
                <Versus job={job} />
              </Table.Td>
              <Table.Td>
                <RowActions job={job} status={status} />
              </Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

function JobState({ job, progress }: { job: TranscodeItem; progress: TranscodeProgress | null }) {
  const { t } = useTranslation("transcode");
  const progressText = useProgressText();
  return (
    <Stack gap={2}>
      <Badge size="sm" variant="light" color={toneColor(STATUS_TONE[job.status])}>
        {t(`status.${job.status}`)}
      </Badge>
      {progress !== null && <Text size="xs">{progressText(progress)}</Text>}
      {job.problem != null && <Text size="xs">{t(`problem.${job.problem}`)}</Text>}
      {job.status === "waiting" && job.wait_until != null && (
        <Text size="xs">{t("table.waitUntil", { time: formatTime(job.wait_until) })}</Text>
      )}
      {job.detail != null && (
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {job.detail}
        </Text>
      )}
      {job.half_done && (
        <Text size="xs" c={toneColor("warning")}>
          {t(job.can_restore ? "table.halfRestored" : "table.halfReplaced")}
        </Text>
      )}
      {job.replaced_at != null && (
        <Text size="xs">{t("table.replacedAt", { time: formatTime(job.replaced_at) })}</Text>
      )}
      {job.uploaded_at != null && (
        <Text size="xs">{t("table.uploadedAt", { time: formatTime(job.uploaded_at) })}</Text>
      )}
      {job.kept != null && (
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {t("table.kept", { path: job.kept })}
        </Text>
      )}
    </Stack>
  );
}

/** 转好以后是实际大小与画质分, 之前是估计的大小. */
function Result({ job, limit }: { job: TranscodeItem; limit: number }) {
  const { t } = useTranslation("transcode");
  if (job.output_size != null)
    return (
      <>
        <Text size="sm">{sizeOf(job.output_size, job.source_size)}</Text>
        {job.near_source && (
          <Tooltip
            label={t("table.nearSourceHint", {
              percent: percentOf(job.output_size, job.source_size),
              limit,
            })}
            multiline
            maw={360}
            events={{ hover: true, focus: true, touch: true }}
          >
            <Badge size="sm" variant="light" color={toneColor("warning")} tabIndex={0}>
              {t("table.nearSource")}
            </Badge>
          </Tooltip>
        )}
        {job.score != null && (
          <Text size="xs" c="dimmed">
            {t("table.score", { score: formatScore(job.score) })}
          </Text>
        )}
        {job.output != null && job.replaced_at == null && (
          <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
            {job.output}
          </Text>
        )}
      </>
    );
  if (job.estimate == null) return null;
  return (
    <Text size="xs" c="dimmed">
      {t("table.estimate", { size: sizeOf(job.estimate, job.source_size) })}
    </Text>
  );
}

function Versus({ job }: { job: TranscodeItem }) {
  const { t } = useTranslation("transcode");
  if (job.verdict == null) return null;
  const old = job.compare;
  const facts =
    old == null
      ? []
      : [
          formatFileSize(old.size),
          old.codec === "" ? "" : pictureFacts(old),
          old.old_score == null ? "" : t("table.score", { score: formatScore(old.old_score) }),
        ].filter((fact) => fact !== "");
  return (
    <Stack gap={2}>
      <Badge size="sm" variant="light" color={toneColor(VERDICT_TONE[job.verdict])}>
        {t(`verdict.${job.verdict}`)}
      </Badge>
      {facts.length > 0 && (
        <Tooltip
          label={old?.path}
          multiline
          maw={360}
          events={{ hover: true, focus: true, touch: true }}
          disabled={!old?.path}
        >
          <Text size="xs" c="dimmed">
            {t(job.replaced_at == null ? "table.existing" : "table.before", {
              facts: facts.join(" · "),
            })}
          </Text>
        </Tooltip>
      )}
      {old?.new_score != null && (
        <Text size="xs" c="dimmed">
          {t("table.newScore", { score: formatScore(old.new_score) })}
        </Text>
      )}
      {old != null && old.note !== "" && (
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {old.note}
        </Text>
      )}
    </Stack>
  );
}

function RowActions({ job, status }: { job: TranscodeItem; status: TranscodeStatusResponse }) {
  const { t } = useTranslation("transcode");
  const { top, retry, recompare, upload } = useTranscodeActions();
  const ask = useAskFirst(status);
  const body = { ids: [job.id] };
  const actions = [
    {
      key: "replace",
      show: job.can_replace && status.replaced_folder !== "",
      Icon: IconReplace,
      go: () => ask.replace([job]),
    },
    {
      key: "restore",
      show: job.can_restore && status.replaced_folder !== "",
      Icon: IconRestore,
      go: () => ask.restore([job]),
    },
    {
      key: "upload",
      show: job.can_upload,
      Icon: IconCloudUpload,
      go: () => askUpload(t, 1, () => upload.mutate({ body })),
    },
    { key: "drop", show: job.can_upload, Icon: IconTrash, go: () => ask.drop([job]) },
    {
      key: "top",
      show: job.can_top,
      Icon: IconArrowBarToUp,
      go: () => top.mutate({ path: { job_id: job.id } }),
    },
    {
      key: "retry",
      show: job.can_retry,
      Icon: IconRefresh,
      go: () => retry.mutate({ body }),
    },
    {
      key: "recompare",
      show: job.can_recompare,
      Icon: IconGitCompare,
      go: () => recompare.mutate({ body }),
    },
    { key: "restart", show: job.can_restart, Icon: IconArrowBackUp, go: () => ask.restart([job]) },
    { key: "cancel", show: job.can_cancel, Icon: IconBan, go: () => ask.cancel([job]) },
  ] as const;
  return (
    <Group gap={4} wrap="nowrap" justify="flex-end">
      {actions
        .filter((action) => action.show)
        .map(({ key, Icon, go }) => (
          <HintedActionIcon
            key={key}
            variant="subtle"
            color={key === "drop" ? toneColor("danger") : undefined}
            label={t(`actions.${key}`)}
            onClick={go}
          >
            <Icon size={16} />
          </HintedActionIcon>
        ))}
    </Group>
  );
}
