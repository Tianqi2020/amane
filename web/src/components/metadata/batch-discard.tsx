import {
  ActionIcon,
  Alert,
  Badge,
  Button,
  Checkbox,
  Chip,
  Collapse,
  Group,
  Modal,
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
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  discardMetadataBatchMutation,
  getConfigOptions,
  listMetadataQueryKey,
  restoreDiscardBatchMutation,
} from "@/client/@tanstack/react-query.gen";
import { getTaskGroup } from "@/client/sdk.gen";
import type { MetadataDiscardBatchResponse } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirmWithCheckbox } from "@/lib/confirm";
import {
  buildDiscardItems,
  type DiscardCandidate,
  type DiscardOverride,
  discardSkipOf,
  restorableIds,
} from "@/lib/media/batch-discard";

/** 轮询任务组到结束, 期间与结束时刷新片库列表, 结束后给出结果摘要. */
function useGroupWatcher(kind: "discard" | "restore") {
  const { t } = useTranslation("metadata");
  const queryClient = useQueryClient();
  return function watch(groupId: number | null | undefined) {
    if (groupId == null) return;
    void (async () => {
      for (let attempt = 0; attempt < 2400; attempt += 1) {
        const { data } = await getTaskGroup({ path: { group_id: groupId } });
        void queryClient.invalidateQueries({ queryKey: listMetadataQueryKey() });
        if (data?.status === "finished") {
          const failed = data.counts.failed ?? 0;
          notifications.show({
            message: t(failed > 0 ? `batchDiscard.${kind}Failed` : `batchDiscard.${kind}Done`, {
              count: data.total,
              failed,
            }),
            color: failed > 0 ? "red" : "blue",
            autoClose: failed > 0 ? false : 5000,
          });
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 2000));
      }
    })();
  };
}

function reportSubmitted(
  t: TFunction<["metadata", "common"]>,
  kind: "discard" | "restore",
  response: MetadataDiscardBatchResponse,
) {
  const skipped = response.skipped.length;
  notifications.show({
    message:
      t(`batchDiscard.${kind}Submitted`, { count: response.submitted }) +
      (skipped > 0 ? t("batchDiscard.skippedSuffix", { count: skipped }) : ""),
    color: response.submitted > 0 ? "blue" : "yellow",
  });
}

interface BatchDiscardActionsProps {
  /** 当前选中的影片 (跨页时由调用方从已见过的条目里取). */
  items: readonly DiscardCandidate[];
  /** 提交成功后调用 (调用方清空选择). */
  onSubmitted?: () => void;
}

/** 选择工具条里的「批量弃置」「批量撤销弃置」两个按钮与它们的对话框. */
export function BatchDiscardActions({ items, onSubmitted }: BatchDiscardActionsProps) {
  const { t } = useTranslation(["metadata", "common"]);
  const [open, setOpen] = useState(false);
  const restorable = restorableIds(items);
  const watchRestore = useGroupWatcher("restore");
  const restore = useMutation({
    ...restoreDiscardBatchMutation(),
    onSuccess: (response) => {
      reportSubmitted(t, "restore", response);
      watchRestore(response.group_id);
      onSubmitted?.();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  async function handleRestore() {
    const result = await confirmWithCheckbox({
      title: t("batchDiscard.restoreTitle"),
      message: t("batchDiscard.confirmRestore", { count: restorable.length }),
      confirmLabel: t("discard.restore"),
      danger: false,
      checkbox: { label: t("batchDiscard.clearOnlyOption") },
    });
    if (!result.ok) return;
    restore.mutate({ body: { ids: restorable, clear_only: result.checked } });
  }

  return (
    <>
      <Button
        size="xs"
        variant="light"
        color="orange"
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
          onClose={() => setOpen(false)}
          onSubmitted={() => {
            setOpen(false);
            onSubmitted?.();
          }}
        />
      )}
    </>
  );
}

interface BatchDiscardDialogProps {
  items: readonly DiscardCandidate[];
  onClose: () => void;
  onSubmitted: () => void;
}

function toggled(set: ReadonlySet<number>, id: number): Set<number> {
  const next = new Set(set);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}

export function BatchDiscardDialog({ items, onClose, onSubmitted }: BatchDiscardDialogProps) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const { data: config } = useQuery(getConfigOptions());
  const presets = config?.discard?.preset_reasons ?? [];
  const archiveRoot = config?.discard?.archive_root ?? "";
  const [chosen, setChosen] = useState<string[]>([]);
  const [custom, setCustom] = useState<string[]>([]);
  const [comment, setComment] = useState("");
  const [overrides, setOverrides] = useState<Record<number, DiscardOverride | undefined>>({});
  const [excluded, setExcluded] = useState<ReadonlySet<number>>(new Set());
  const [expanded, setExpanded] = useState<ReadonlySet<number>>(new Set());
  const watchDiscard = useGroupWatcher("discard");

  const sharedReasons = [...new Set([...chosen, ...custom])];
  const payload = buildDiscardItems(
    items,
    { reasons: sharedReasons, comment },
    overrides,
    excluded,
  );

  const mutation = useMutation({
    ...discardMetadataBatchMutation(),
    onSuccess: (response) => {
      reportSubmitted(t, "discard", response);
      watchDiscard(response.group_id);
      // 新原因已并入预设.
      void queryClient.invalidateQueries({ queryKey: getConfigOptions().queryKey });
      onSubmitted();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  function patchOverride(id: number, patch: DiscardOverride) {
    setOverrides((prev) => ({ ...prev, [id]: { ...prev[id], ...patch } }));
  }

  const canSubmit = archiveRoot !== "" && payload.length > 0;

  return (
    <Modal opened onClose={onClose} title={t("batchDiscard.title")} size="xl">
      <Stack gap="md">
        {archiveRoot === "" && (
          <Alert color="red" variant="light">
            {t("batchDiscard.noArchiveRoot")}
          </Alert>
        )}
        <Alert color="orange" variant="light">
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
                        <Badge size="xs" color="orange" variant="light">
                          {t("batchDiscard.customized")}
                        </Badge>
                      )}
                      <ActionIcon
                        variant="subtle"
                        color="gray"
                        size="sm"
                        disabled={skip !== null}
                        aria-label={t("batchDiscard.customize")}
                        aria-expanded={open}
                        onClick={() => setExpanded((prev) => toggled(prev, item.id))}
                      >
                        {open ? <IconChevronUp size={14} /> : <IconChevronDown size={14} />}
                      </ActionIcon>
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
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            {t("common:actions.cancel")}
          </Button>
          <Button
            color="orange"
            loading={mutation.isPending}
            disabled={!canSubmit}
            onClick={() => mutation.mutate({ body: { items: payload } })}
          >
            {t("batchDiscard.confirm", { count: payload.length })}
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
