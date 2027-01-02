import {
  Alert,
  Badge,
  Button,
  Card,
  Chip,
  Group,
  Stack,
  TagsInput,
  Text,
  Textarea,
  Title,
  Tooltip,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconArchive, IconArrowBackUp } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  discardMetadataMutation,
  getConfigOptions,
  getDiscardArchivesOptions,
  getMetadataQueryKey,
  listMetadataQueryKey,
  restoreDiscardMutation,
  restoreInternalCacheMutation,
} from "@/client/@tanstack/react-query.gen";
import { getTask } from "@/client/sdk.gen";
import type { MetadataResponse, DiscardPackStatus } from "@/client/types.gen";
import { DiscardCloudActions } from "@/components/cloud115/discard-cloud";
import { FormModal } from "@/components/common/form-modal";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { DeleteDiscardedDataButton } from "./discarded-data-delete";

/** 弃置 / 撤销都是后台任务: 轮询到任务结束, 再交给调用方 (失败时带任务的原因). */
function useWatchedTask(onSettled: (error: string | null) => void) {
  const { t } = useTranslation(["metadata", "common"]);
  const [watching, setWatching] = useState(false);
  const aliveRef = useRef(true);
  const settledRef = useRef(onSettled);
  useEffect(() => {
    settledRef.current = onSettled;
  });
  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  async function watch(taskId: number) {
    setWatching(true);
    let errors = 0;
    try {
      while (aliveRef.current) {
        let data;
        try {
          ({ data } = await getTask({ path: { task_id: taskId }, throwOnError: true }));
          errors = 0;
        } catch (err) {
          // (fork) 连续查不到就停下并说明, 不一直转圈.
          errors += 1;
          if (errors >= 3 && aliveRef.current) {
            notifications.show({
              message: t("discard.watchLost", {
                reason: extractErrorMessage(err, t("common:toast.operationFailed")),
              }),
              color: "red",
              autoClose: false,
            });
            return;
          }
        }
        if (data?.status === "done" || data?.status === "failed") {
          if (aliveRef.current)
            settledRef.current(data.status === "failed" ? (data.error ?? "") : null);
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 1500));
      }
    } finally {
      if (aliveRef.current) setWatching(false);
    }
  }

  return { watching, watch: (taskId: number) => void watch(taskId) };
}

function useRefreshDetail(metadataId: number) {
  const queryClient = useQueryClient();
  return () => {
    void queryClient.invalidateQueries({
      queryKey: getMetadataQueryKey({ path: { metadata_id: metadataId } }),
    });
    void queryClient.invalidateQueries({ queryKey: listMetadataQueryKey() });
  };
}

/** 弃置一部影片: 入口由页面自己放 (详情页在「更多」里), 这里给弹窗、打开它的函数与是否在做. */
export function useDiscardFilm(metadataId: number) {
  const { t } = useTranslation(["metadata", "common"]);
  const [open, setOpen] = useState(false);
  const refresh = useRefreshDetail(metadataId);
  const queryClient = useQueryClient();
  const { data: config } = useQuery(getConfigOptions());
  const presets = config?.discard?.preset_reasons ?? [];
  const [chosen, setChosen] = useState<string[]>([]);
  const [custom, setCustom] = useState<string[]>([]);
  const [comment, setComment] = useState("");
  // (fork) 换了影片就丢掉草稿, 免得上一部预填的说明带过去.
  const [draftFor, setDraftFor] = useState(metadataId);
  if (draftFor !== metadataId) {
    setDraftFor(metadataId);
    setOpen(false);
    setChosen([]);
    setCustom([]);
    setComment("");
  }

  const task = useWatchedTask((error) => {
    refresh();
    if (error === null) {
      notifications.show({ message: t("discard.done"), color: "teal" });
    } else {
      notifications.show({
        title: t("discard.failed"),
        message: error || t("common:toast.operationFailed"),
        color: "red",
        autoClose: false,
      });
    }
  });

  const mutation = useMutation({
    ...discardMetadataMutation(),
    onSuccess: (response) => {
      setOpen(false);
      setChosen([]);
      setCustom([]);
      setComment("");
      task.watch(response.task_id);
      notifications.show({ message: t("discard.submitted"), color: "blue" });
      // 新原因已并入预设.
      void queryClient.invalidateQueries({ queryKey: getConfigOptions().queryKey });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  const reasons = [...new Set([...chosen, ...custom.map((item) => item.trim())])].filter(Boolean);

  const modal = (
    <FormModal
      opened={open}
      onClose={() => setOpen(false)}
      title={t("discard.title")}
      size="simple"
      submitting={mutation.isPending}
      submitColor="yellow"
      submitLabel={t("discard.confirm")}
      onSubmit={() =>
        mutation.mutate({
          path: { metadata_id: metadataId },
          body: { reasons, comment: comment.trim() },
        })
      }
    >
      <Stack gap="md">
        <Alert color="yellow" variant="light">
          {t("discard.notice")}
        </Alert>
        <div>
          <Text size="sm" fw={500} mb={6}>
            {t("discard.reasons")}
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
          label={t("discard.comment")}
          value={comment}
          onChange={(event) => setComment(event.currentTarget.value)}
          autosize
          minRows={2}
          maxRows={6}
        />
      </Stack>
    </FormModal>
  );
  // (fork) 带预填打开: 已选的原因与写过的评价保留, 仍由用户自己点确认.
  function openWith({ reason, comment: note }: { reason: string; comment: string }) {
    const add = (list: string[]) => (list.includes(reason) ? list : [...list, reason]);
    if (presets.includes(reason)) setChosen(add);
    else setCustom(add);
    setComment((current) => (current.trim() ? current : note));
    setOpen(true);
  }
  return { modal, open: () => setOpen(true), openWith, busy: task.watching || mutation.isPending };
}

/** 一个包: 文件名、是否加密 (钥匙编号)、在 / 缺失 / 连不上. */
function PackLine({ label, pack }: { label: string; pack?: DiscardPackStatus | null }) {
  const { t } = useTranslation("metadata");
  if (!pack) return null;
  const name = pack.path.split(/[\\/]/).pop();
  return (
    <Group gap={6} wrap="nowrap">
      <Text size="xs" c="dimmed">
        {label}
      </Text>
      <Tooltip label={pack.path}>
        <Text size="xs" ff="monospace" truncate="end">
          {name}
        </Text>
      </Tooltip>
      <Text size="xs" c="dimmed">
        {pack.encrypted
          ? t("discard.pack.encrypted", { key: pack.key_id ?? "?" })
          : t("discard.pack.plain")}
      </Text>
      {pack.found_path && (
        <Tooltip label={pack.found_path}>
          <Text size="xs" c="dimmed" truncate="end">
            {t("discard.pack.foundAt", { path: pack.found_path })}
          </Text>
        </Tooltip>
      )}
      {pack.remote_path != null && (
        <Tooltip label={pack.remote_path}>
          <Badge size="xs" color="teal" variant="light">
            {t("discard.pack.onCloud")}
          </Badge>
        </Tooltip>
      )}
      {pack.state === "missing" && pack.remote_path == null && (
        <Badge size="xs" color="red" variant="light">
          {t("discard.pack.notFound")}
        </Badge>
      )}
      {(pack.state === "unreachable" || pack.state === "relocated") && (
        <Badge size="xs" color="yellow" variant="light">
          {t("discard.archiveUnreachable")}
        </Badge>
      )}
    </Group>
  );
}

/** 弃置态: 原因、评价、时间、压缩包位置, 以及「撤销弃置」. */
export function DiscardedPanel({ item }: { item: MetadataResponse }) {
  const { t } = useTranslation(["metadata", "common"]);
  const refresh = useRefreshDetail(item.id);
  const navigate = useNavigate();
  const { data: archives } = useQuery(
    getDiscardArchivesOptions({ path: { metadata_id: item.id } }),
  );
  const record = item.discard;
  const list = archives?.archives ?? [];
  const unreachable = list.filter((archive) => archive.state === "unreachable");
  const relocated = list.filter((archive) => archive.state === "relocated");
  const missingList = list.filter((archive) => archive.state === "missing");
  // 全缺才能只清状态 (记录里没有压缩包时同样); 只缺一部分时清掉记录会让完好的压缩包没人指向, 要先找回再放回.
  const missing = list.every((archive) => archive.state === "missing");
  // 缺的包 115 上都有: 不是丢了, 先取回再撤销.
  const away =
    missingList.length > 0 &&
    missingList.every((archive) => archive.video_pack?.remote_path != null);
  const partial = missingList.length > 0 && !missing && !away;
  const unsent = list
    .flatMap((archive) => [archive.video_pack, archive.data_pack, archive.internal_pack])
    .some((pack) => pack?.state === "present" && pack.remote_path == null);
  const blocked =
    archives === undefined ||
    unreachable.length > 0 ||
    relocated.length > 0 ||
    partial ||
    (away && !missing);

  const task = useWatchedTask((error) => {
    refresh();
    if (error === null) {
      notifications.show({ message: t("discard.restored"), color: "teal" });
    } else {
      notifications.show({
        title: t("discard.restoreFailed"),
        message: error || t("common:toast.operationFailed"),
        color: "red",
        autoClose: false,
      });
    }
  });

  const mutation = useMutation({
    ...restoreDiscardMutation(),
    onSuccess: (response) => {
      task.watch(response.task_id);
      notifications.show({ message: t("discard.restoreSubmitted"), color: "blue" });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  async function handleRestore() {
    const clearOnly = missing;
    const ok = await confirm({
      title: t("discard.restore"),
      message: !clearOnly
        ? t("discard.confirmRestore")
        : away
          ? t("discard.confirmClearAway")
          : t("discard.confirmClearOnly"),
      confirmLabel: clearOnly ? t("discard.clearOnly") : t("discard.restore"),
    });
    if (!ok) return;
    mutation.mutate({ path: { metadata_id: item.id }, body: { clear_only: clearOnly } });
  }

  return (
    <Card withBorder radius="md" p="md">
      <Stack gap="xs">
        <Group justify="space-between" align="center">
          <Group gap="xs">
            <IconArchive size={18} aria-hidden />
            <Title order={5}>{t("discard.state")}</Title>
            {item.discarded_at && (
              <Text size="sm" c="dimmed">
                {new Date(item.discarded_at).toLocaleString()}
              </Text>
            )}
          </Group>
          <Group gap="xs">
            <DeleteDiscardedDataButton
              metadataId={item.id}
              number={item.number}
              disabled={task.watching || mutation.isPending}
              onDeleted={() => void navigate({ to: "/meta" })}
            />
            <Button
              size="xs"
              variant="light"
              leftSection={<IconArrowBackUp size={14} />}
              loading={task.watching || mutation.isPending}
              disabled={blocked}
              onClick={() => void handleRestore()}
            >
              {missing ? t("discard.clearOnly") : t("discard.restore")}
            </Button>
          </Group>
        </Group>
        {record?.reasons && record.reasons.length > 0 && (
          <Group gap={6}>
            {record.reasons.map((reason) => (
              <Badge key={reason} color="yellow" variant="light">
                {reason}
              </Badge>
            ))}
          </Group>
        )}
        {record?.comment && <Text size="sm">{record.comment}</Text>}
        <Text size="xs" c="dimmed">
          {t("discard.trailerOnly")}
        </Text>
        {unreachable.length > 0 && (
          <Alert color="yellow" variant="light">
            {t(`discard.unreachable.${unreachable[0].cause ?? "disk_offline"}`)}
          </Alert>
        )}
        {relocated.length > 0 && (
          <Alert color="yellow" variant="light">
            {t("discard.archivesRelocated")}
          </Alert>
        )}
        <DiscardCloudActions
          metadataId={item.id}
          unsent={unsent}
          away={away}
          onRestoring={task.watch}
        />
        {partial && (
          <Alert color="yellow" variant="light">
            <Stack gap={4}>
              <Text size="sm">{t("discard.archivesPartial", { count: missingList.length })}</Text>
              {missingList.map((archive) => (
                <Text key={archive.archive_path} size="xs" ff="monospace">
                  {archive.archive_path}
                </Text>
              ))}
            </Stack>
          </Alert>
        )}
        {list.map((archive) => (
          <Stack key={archive.archive_path} gap={2}>
            <Group gap="xs" wrap="nowrap">
              <Text size="xs" ff="monospace" truncate="end" style={{ flex: 1, minWidth: 0 }}>
                {archive.archive_path}
              </Text>
              {archive.state === "missing" && archive.video_pack?.remote_path == null && (
                <Badge size="xs" color="red" variant="light">
                  {t("discard.archiveMissing")}
                </Badge>
              )}
              {(archive.state === "unreachable" || archive.state === "relocated") && (
                <Badge size="xs" color="yellow" variant="light">
                  {t("discard.archiveUnreachable")}
                </Badge>
              )}
            </Group>
            <PackLine label={t("discard.pack.video")} pack={archive.video_pack} />
            <PackLine label={t("discard.pack.data")} pack={archive.data_pack} />
            <PackLine label={t("discard.pack.internal")} pack={archive.internal_pack} />
          </Stack>
        ))}
      </Stack>
    </Card>
  );
}

/** (fork) 撤销弃置时缓存包没还原成: 在详情页补做. */
export function RestoreInternalCard({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation(["metadata", "common"]);
  const refresh = useRefreshDetail(metadataId);
  const mutation = useMutation({
    ...restoreInternalCacheMutation(),
    onSuccess: () => {
      notifications.show({ message: t("discard.restoreInternal.done"), color: "teal" });
      refresh();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
        autoClose: false,
      }),
  });
  return (
    <Alert color="yellow" variant="light">
      <Group justify="space-between" align="center">
        <Text size="sm">{t("discard.restoreInternal.note")}</Text>
        <Button
          size="xs"
          variant="light"
          loading={mutation.isPending}
          onClick={() => mutation.mutate({ path: { metadata_id: metadataId } })}
        >
          {t("discard.restoreInternal.action")}
        </Button>
      </Group>
    </Alert>
  );
}
