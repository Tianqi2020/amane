import {
  Alert,
  Badge,
  Button,
  Checkbox,
  Chip,
  Collapse,
  Group,
  ScrollArea,
  Stack,
  TagsInput,
  Text,
  Textarea,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconArchive, IconArrowBackUp, IconChevronDown, IconChevronUp } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { TFunction } from "i18next";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { getConfigOptions, listMetadataQueryKey } from "@/client/@tanstack/react-query.gen";
import {
  cloud115JobsUndiscard,
  discardMetadataBatch,
  getTaskGroup,
  restoreDiscardBatch,
} from "@/client/sdk.gen";
import type { MetadataDiscardBatchItem } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import {
  buildDiscardItems,
  type ChunkFailure,
  type DiscardCandidate,
  type DiscardOverride,
  discardSkipOf,
  type MergedBatchResult,
  mergeBatchResponses,
  restorableIds,
  runChunks,
} from "@/lib/media/batch-discard";
import { FormModal } from "@/components/common/form-modal";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";

const CLEAR_LIST_LIMIT = 20;
/** (fork) 跟进任务时连续出错几次就停下并提示. */
const WATCH_ERROR_LIMIT = 3;

type BatchKind = "discard" | "restore";

/** 轮询任务组到全部结束, 期间与结束时刷新片库列表, 结束后给出结果摘要; 组件卸载 (离开页面) 后停止. */
function useGroupWatcher() {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const aliveRef = useRef(true);
  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);
  return function watch(kind: BatchKind, groupIds: readonly number[]) {
    if (groupIds.length === 0) return;
    void (async () => {
      let errors = 0;
      for (let attempt = 0; attempt < 2400 && aliveRef.current; attempt += 1) {
        let groups;
        try {
          groups = await Promise.all(
            groupIds.map(
              async (groupId) =>
                (await getTaskGroup({ path: { group_id: groupId }, throwOnError: true })).data,
            ),
          );
          errors = 0;
        } catch (err) {
          if (!aliveRef.current) return;
          errors += 1;
          if (errors >= WATCH_ERROR_LIMIT) {
            notifications.show({
              message: t("discard.watchLost", {
                reason: extractErrorMessage(err, t("common:toast.operationFailed")),
              }),
              color: "red",
              autoClose: false,
            });
            return;
          }
          await new Promise((resolve) => setTimeout(resolve, 2000));
          continue;
        }
        if (!aliveRef.current) return;
        void queryClient.invalidateQueries({ queryKey: listMetadataQueryKey() });
        if (groups.every((group) => group?.status === "finished")) {
          const failed = groups.reduce((sum, group) => sum + (group?.counts.failed ?? 0), 0);
          const total = groups.reduce((sum, group) => sum + (group?.total ?? 0), 0);
          notifications.show({
            message: t(failed > 0 ? `batchDiscard.${kind}Failed` : `batchDiscard.${kind}Done`, {
              count: total,
              failed,
            }),
            color: failed > 0 ? "red" : "blue",
            autoClose: failed > 0 ? false : 5000,
          });
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 2000));
      }
      if (aliveRef.current) {
        notifications.show({ message: t("discard.watchTimeout"), color: "yellow" });
      }
    })();
  };
}

function reportSubmitted(
  t: TFunction<["metadata", "common"]>,
  kind: BatchKind,
  result: MergedBatchResult,
) {
  notifications.show({
    message:
      t(`batchDiscard.${kind}Submitted`, { count: result.submitted }) +
      (result.skipped > 0 ? t("batchDiscard.skippedSuffix", { count: result.skipped }) : ""),
    color: result.submitted > 0 ? "blue" : "yellow",
  });
}

interface BatchDiscardActionsProps {
  /** 当前选中的影片 (跨页时由调用方从已见过的条目里取). */
  items: readonly DiscardCandidate[];
  /** 提交成功后调用 (调用方清空选择). */
  onSubmitted?: () => void;
}

/** 选择工具条里的「批量弃置」「批量撤销弃置」两个按钮与它们的对话框; 超过 500 部自动分批提交并合并结果. */
export function BatchDiscardActions({ items, onSubmitted }: BatchDiscardActionsProps) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const restorable = restorableIds(items);
  const watch = useGroupWatcher();
  const failed = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });

  /** 汇报已提交的批次并监视它们; 中途有一批失败时再追加说明 (前面已提交的不会撤回, 重试时后端会自动跳过). */
  function settle(
    kind: BatchKind,
    responses: Parameters<typeof mergeBatchResponses>[0],
    failure: ChunkFailure | null,
  ) {
    const result = mergeBatchResponses(responses);
    if (responses.length > 0) {
      reportSubmitted(t, kind, result);
      watch(kind, result.groupIds);
    }
    if (failure !== null) {
      notifications.show({
        message: t("batchDiscard.chunkFailed", {
          batch: failure.batch,
          batches: failure.batches,
          reason: extractErrorMessage(failure.error, t("common:toast.operationFailed")),
          done: result.submitted,
        }),
        color: "red",
        autoClose: false,
      });
    }
    return result;
  }

  const discard = useMutation({
    mutationFn: (payload: MetadataDiscardBatchItem[]) =>
      runChunks(payload, async (part) => {
        const { data } = await discardMetadataBatch({ body: { items: part }, throwOnError: true });
        return data;
      }),
    onSuccess: ({ responses, failure }) => {
      settle("discard", responses, failure);
      // 新原因已并入预设.
      void queryClient.invalidateQueries({ queryKey: getConfigOptions().queryKey });
      if (failure === null) {
        setOpen(false);
        onSubmitted?.();
      }
    },
    onError: failed,
  });

  const restore = useMutation({
    mutationFn: async (vars: { ids: number[]; dryRun: boolean; expectedClearOnly?: number[] }) => {
      const run = await runChunks(vars.ids, async (part) => {
        const { data } = await restoreDiscardBatch({
          body: {
            ids: part,
            mode: "auto",
            dry_run: vars.dryRun,
            expected_clear_only_ids: vars.expectedClearOnly,
          },
          throwOnError: true,
        });
        return data;
      });
      return run;
    },
    onError: failed,
  });

  async function handleRestore() {
    // 先试算: 后端逐部判断压缩包在不在, 才知道哪些放回、哪些只清状态; 试算失败不提交任何东西.
    const dry = await restore.mutateAsync({ ids: restorable, dryRun: true }).catch(() => null);
    if (dry === null) return;
    if (dry.failure !== null) return failed(dry.failure.error);
    const plan = mergeBatchResponses(dry.responses);
    const away = plan.onCloudIds;
    if (plan.restoreCount + plan.clearOnlyCount + away.length === 0) {
      notifications.show({
        message: t("batchDiscard.nothingToRestore", { count: plan.skipped }),
        color: "yellow",
      });
      return;
    }
    const clearNumbers = items
      .filter((item) => plan.clearOnlyIds.includes(item.id))
      .map((item) => item.number);
    const shown = clearNumbers.slice(0, CLEAR_LIST_LIMIT).join(", ");
    const ok = await confirm({
      title: t("batchDiscard.restoreTitle"),
      message: t("batchDiscard.confirmRestorePlan", {
        restore: plan.restoreCount,
        clear: plan.clearOnlyCount,
        skipped: plan.skipped - away.length,
        away: away.length === 0 ? "" : t("batchDiscard.awayList", { count: away.length }),
        list:
          clearNumbers.length === 0
            ? ""
            : t("batchDiscard.clearList", {
                numbers: shown,
                // (fork) 超出上限才写「另 N 部」; 直接传数字会拼在最后一个番号后面.
                more:
                  clearNumbers.length > CLEAR_LIST_LIMIT
                    ? t("batchDiscard.clearListMore", {
                        count: clearNumbers.length - CLEAR_LIST_LIMIT,
                      })
                    : "",
              }),
      }),
      confirmLabel: t("discard.restore"),
      danger: false,
    });
    if (!ok) return;
    if (away.length > 0) {
      const sent = await runChunks(away, async (part) => {
        const { data } = await cloud115JobsUndiscard({
          body: { metadata_ids: part },
          throwOnError: true,
        });
        return data.changed;
      });
      if (sent.failure !== null) return failed(sent.failure.error);
      notifications.show({
        message: t("batchDiscard.awaySubmitted", {
          count: sent.responses.reduce((sum, changed) => sum + changed, 0),
        }),
        color: "blue",
      });
      if (plan.restoreCount + plan.clearOnlyCount === 0) return onSubmitted?.();
    }
    const real = await restore
      // 只提交试算得出的这些: 试算时被跳过的不再发 (免得在确认之后又多处理了没确认过的).
      .mutateAsync({
        ids: [...plan.restoreIds, ...plan.clearOnlyIds],
        dryRun: false,
        expectedClearOnly: plan.clearOnlyIds,
      })
      .catch(() => null);
    if (real === null) return;
    settle("restore", real.responses, real.failure);
    if (real.failure === null) onSubmitted?.();
  }

  return (
    <>
      <Button
        size="xs"
        variant="light"
        color="yellow"
        leftSection={<IconArchive size={14} />}
        disabled={items.length === 0}
        onClick={() => setOpen(true)}
      >
        {t("batchDiscard.action")}
      </Button>
      <Button
        size="xs"
        variant="light"
        leftSection={<IconArrowBackUp size={14} />}
        loading={restore.isPending}
        disabled={restorable.length === 0}
        onClick={() => void handleRestore()}
      >
        {t("batchDiscard.restoreAction")}
      </Button>
      {open && (
        <BatchDiscardDialog
          items={items}
          submitting={discard.isPending}
          onClose={() => setOpen(false)}
          onSubmit={(payload) => discard.mutate(payload)}
        />
      )}
    </>
  );
}

interface BatchDiscardDialogProps {
  items: readonly DiscardCandidate[];
  submitting: boolean;
  onClose: () => void;
  onSubmit: (payload: MetadataDiscardBatchItem[]) => void;
}

function toggled(set: ReadonlySet<number>, id: number): Set<number> {
  const next = new Set(set);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}

export function BatchDiscardDialog({
  items,
  submitting,
  onClose,
  onSubmit,
}: BatchDiscardDialogProps) {
  const { t } = useTranslation(["metadata", "common"]);
  const { data: config } = useQuery(getConfigOptions());
  const presets = config?.discard?.preset_reasons ?? [];
  const archiveRoot = config?.discard?.archive_root ?? "";
  const [chosen, setChosen] = useState<string[]>([]);
  const [custom, setCustom] = useState<string[]>([]);
  const [comment, setComment] = useState("");
  const [overrides, setOverrides] = useState<Record<number, DiscardOverride | undefined>>({});
  const [excluded, setExcluded] = useState<ReadonlySet<number>>(new Set());
  const [expanded, setExpanded] = useState<ReadonlySet<number>>(new Set());

  const sharedReasons = [...new Set([...chosen, ...custom])];
  const payload = buildDiscardItems(
    items,
    { reasons: sharedReasons, comment },
    overrides,
    excluded,
  );

  function patchOverride(id: number, patch: DiscardOverride) {
    setOverrides((prev) => ({ ...prev, [id]: { ...prev[id], ...patch } }));
  }

  const canSubmit = archiveRoot !== "" && payload.length > 0;

  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("batchDiscard.title")}
      size="form"
      submitting={submitting}
      submitDisabled={!canSubmit}
      submitColor="yellow"
      submitLabel={t("batchDiscard.confirm", { count: payload.length })}
      onSubmit={() => onSubmit(payload)}
    >
      <Stack gap="md">
        {archiveRoot === "" && (
          <Alert color="red" variant="light">
            {t("batchDiscard.noArchiveRoot")}
          </Alert>
        )}
        <Alert color="yellow" variant="light">
          {t("discard.notice")}
        </Alert>
        <div>
          <Text size="sm" fw={500} mb={6}>
            {t("batchDiscard.sharedReasons")}
          </Text>
          <Chip.Group multiple value={chosen} onChange={setChosen}>
            <Group gap={6}>
              {presets.map((reason) => (
                <Chip key={reason} value={reason} size="xs">
                  {reason}
                </Chip>
              ))}
            </Group>
          </Chip.Group>
        </div>
        <TagsInput
          label={t("discard.customReasons")}
          description={t("discard.customReasonsHint")}
          value={custom}
          onChange={setCustom}
        />
        <Textarea
          label={t("batchDiscard.sharedComment")}
          value={comment}
          onChange={(event) => setComment(event.currentTarget.value)}
          autosize
          minRows={2}
          maxRows={6}
        />
        <div>
          <Text size="sm" fw={500} mb={6}>
            {t("batchDiscard.films", { count: items.length })}
          </Text>
          <ScrollArea.Autosize mah={320} type="auto">
            <Stack gap={6}>
              {items.map((item) => {
                const skip = discardSkipOf(item);
                const override = overrides[item.id];
                const open = expanded.has(item.id);
                return (
                  <div key={item.id}>
                    <Group gap="xs" wrap="nowrap">
                      <Checkbox
                        checked={skip === null && !excluded.has(item.id)}
                        disabled={skip !== null}
                        onChange={() => setExcluded((prev) => toggled(prev, item.id))}
                        aria-label={item.number}
                      />
                      <Text size="sm" ff="monospace" fw={600} style={{ flexShrink: 0 }}>
                        {item.number}
                      </Text>
                      <Text size="xs" c="dimmed" truncate="end" style={{ flex: 1, minWidth: 0 }}>
                        {item.title}
                      </Text>
                      {skip !== null && (
                        <Badge size="xs" color="gray" variant="light">
                          {t(`batchDiscard.skip.${skip}`)}
                        </Badge>
                      )}
                      {override != null && (
                        <Badge size="xs" color="yellow" variant="light">
                          {t("batchDiscard.customized")}
                        </Badge>
                      )}
                      <HintedActionIcon
                        label={t("batchDiscard.customize")}
                        variant="subtle"
                        color="gray"
                        size="sm"
                        disabled={skip !== null}
                        aria-expanded={open}
                        onClick={() => setExpanded((prev) => toggled(prev, item.id))}
                      >
                        {open ? <IconChevronUp size={14} /> : <IconChevronDown size={14} />}
                      </HintedActionIcon>
                    </Group>
                    <Collapse expanded={open}>
                      <Stack gap="xs" pl={28} py="xs">
                        <TagsInput
                          size="xs"
                          label={t("batchDiscard.itemReasons")}
                          data={presets}
                          value={override?.reasons ?? sharedReasons}
                          onChange={(value) => patchOverride(item.id, { reasons: value })}
                        />
                        <Textarea
                          size="xs"
                          label={t("batchDiscard.itemComment")}
                          value={override?.comment ?? comment}
                          onChange={(event) =>
                            patchOverride(item.id, { comment: event.currentTarget.value })
                          }
                          autosize
                          minRows={1}
                          maxRows={4}
                        />
                        {override != null && (
                          <Button
                            size="compact-xs"
                            variant="subtle"
                            style={{ alignSelf: "flex-start" }}
                            onClick={() =>
                              setOverrides((prev) => ({ ...prev, [item.id]: undefined }))
                            }
                          >
                            {t("batchDiscard.useShared")}
                          </Button>
                        )}
                      </Stack>
                    </Collapse>
                  </div>
                );
              })}
            </Stack>
          </ScrollArea.Autosize>
        </div>
        <Text size="sm" fw={500}>
          {t("batchDiscard.summary", { count: payload.length, root: archiveRoot || "-" })}
        </Text>
      </Stack>
    </FormModal>
  );
}
